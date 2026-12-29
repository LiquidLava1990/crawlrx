"""Offline regressions for extraction, search and human challenge reporting."""
import asyncio
import time

import pytest

from crawlrx import _search_cache as cache, _search_fusion_helpers as fusion
from crawlrx import _search_parsers as parsers, _utils_html as html
from crawlrx import _utils_metadata as metadata, _utils_readable as reader
from crawlrx import captcha_handoff as handoff


def test_distinct_servers_and_parameters():
    assert fusion.normalize_url("http://[::1]:8080/x;v=1") == "http://[::1]:8080/x;v=1"
    assert fusion.normalize_url("https://EXAMPLE.com:443/x") == "https://example.com/x"
    assert fusion.normalize_url("https://example.com:bad/x").endswith(":bad/x")


def test_redirect_decoded_once():
    assert parsers._decode_ddg_redirect("//duckduckgo.com/l/?uddg=https%3A%2F%2Fex.com%2Fq%3Fs%3D100%2525") == "https://ex.com/q?s=100%25"


def test_empty_main_skipped():
    soup = html.BeautifulSoup("<main> </main><main>Story</main><article>Other</article>", "html.parser")
    assert reader._pick_main_content(soup).text == "Story"


def test_meta_title_and_base():
    doc = '<base href="/news/"><meta name="title" content="Story"><title>Site</title><link rel="canonical" href="item">'
    fields = metadata.extract_metadata(doc, "https://example.org/")
    assert fields["title"] == "Story"
    assert fields["canonical"] == "https://example.org/news/item"


def test_bad_metadata_link_is_local_failure():
    fields = metadata.extract_metadata('<title>Story</title><link rel="icon" href="http://[">', "https://example.org/")
    assert fields["title"] == "Story" and fields["favicon"] is None


def test_markdown_preserves_blocks():
    assert html.clean_text("  Header\t\n  Body  ") == "Header Body"
    assert "# Title\n" in html.html_to_markdown("<h1>Title</h1><p>Body</p>")


def test_stable_search_dedup():
    rows = [{"url": u} for u in (" https://EX.org/a ", "https://ex.org/a", " ", "https://ex.org/A")]
    assert cache.dedup_results(rows) == [rows[0], rows[3]]


def test_key_boundaries():
    assert cache.make_cache_key("a|b", "c", 1, None, None) != cache.make_cache_key("a", "b|c", 1, None, None)


@pytest.mark.parametrize("payload,stamp", [("{}", 0), ("[1]", 0), ("[]", "bad"), ("[]", 86400), ("[]", -3600)])
def test_unusable_cache_rows(tmp_path, monkeypatch, payload, stamp):
    monkeypatch.setattr(cache, "CACHE_DB_PATH", str(tmp_path / "cache.db"))
    cache.cache_init()
    db = cache._connect()
    try:
        db.execute("INSERT INTO search_cache VALUES (?, ?, ?, ?)", ("a", payload, "local", time.time()+stamp if isinstance(stamp, int) else stamp))
        db.commit()
    finally:
        db.close()
    assert cache.cache_get("a") is None


def test_date_range_and_timezone():
    assert fusion.parse_date("999999999999999 years ago") is None
    assert fusion.parse_date("2026-04-02T01:30:00+02:00").hour == 23


@pytest.mark.parametrize("raw", ["inf", "-1", "nan"])
def test_invalid_human_wait(monkeypatch, raw):
    monkeypatch.setenv("CRAWLRX_CAPTCHA_WAIT", raw)
    assert handoff._wait_from_env() == handoff._DEFAULT_WAIT_S


def test_human_window_stalls():
    class Window:
        async def bring_to_front(self):
            await asyncio.sleep(5)

    async def check():
        strategy = handoff.VisibleBrowserHandoff(wait_s=0.02)
        challenge = handoff.CaptchaChallenge("https://example.org", "generic")
        assert not await asyncio.wait_for(strategy.resolve(Window(), challenge), 0.5)
    asyncio.run(check())


def test_broken_human_callback():
    class Broken(handoff.NoHandoff):
        async def resolve_detailed(self, page, challenge):
            return True, None

    handoff.set_handoff(Broken())
    result = {}
    assert asyncio.run(handoff.clear_or_flag(None, "https://example.org", "", "", result)) is None
    assert result["error_type"] == "captcha_required"



def test_queue_backlog_and_shutdown():
    from crawlrx.queue import JobQueue, JobStatus

    async def check():
        queue = JobQueue()
        queue.MAX_CONCURRENT = 2
        started = asyncio.Event()
        calls = []

        async def dispatch(job):
            calls.append(job.job_id)
            if len(calls) == 2:
                started.set()
            await asyncio.Event().wait()

        queue._dispatch_job = dispatch
        queue.start()
        ids = [queue.submit("/crawl", f"https://host{i}.example.org/") for i in range(100)]
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert queue.pending_queue.qsize() == 98
        finally:
            await queue.close()
        assert queue.worker_task.done()
        assert all(queue.get(i).status == JobStatus.FAILED for i in ids)
    asyncio.run(check())


def test_retries_survive_history_eviction():
    from crawlrx.queue import JobQueue, JobStatus
    queue = JobQueue()
    queue.MAX_HISTORY = 1
    first = queue.submit("/crawl", "https://example.org")
    queue.jobs[first].status = JobStatus.RETRYING
    queue.submit("/crawl", "https://example.net")
    assert queue.get(first).status == JobStatus.RETRYING


def test_queue_handles_malformed_result():
    from crawlrx._queue_helpers import execute_job_attempt, DomainRateLimiter

    async def dispatch():
        return ["unexpected"]

    result = asyncio.run(execute_job_attempt(dispatch, DomainRateLimiter(60, 0), "https://example.org", "test"))
    assert not result.success and "JSON object" in result.error_msg


def test_batch_exceptions():
    from crawlrx.batch import _coerce_gather_results
    urls = ["https://example.org"]
    with pytest.raises(MemoryError):
        _coerce_gather_results(urls, [MemoryError()])
    assert "CancelledError" in _coerce_gather_results(urls, [asyncio.CancelledError()])[0].error


def test_cache_overwrite(tmp_path, monkeypatch):
    from crawlrx import cache, persistent_cache
    monkeypatch.setattr(persistent_cache.PersistentCache, "_schedule_cleanup", lambda self: None)
    disk = persistent_cache.PersistentCache(str(tmp_path / "test.db"))
    monkeypatch.setattr(cache, "get_persistent_cache", lambda: disk)
    try:
        memory = cache.ResponseCache(max_size=1)
        memory.set("key", {"v": 1})
        assert disk.get("key") == {"v": 1}
        memory.set("key", None)
        memory.set("other", 1)
        assert disk.get("key") is None
    finally:
        disk.close()


def test_queue_stats_route_precedes_job_lookup(monkeypatch):
    import httpx
    from fastapi import FastAPI
    from crawlrx import queue
    from crawlrx import url_guard

    app = FastAPI()
    app.include_router(queue.router)
    app.add_middleware(url_guard.UrlGuardMiddleware)
    checked = []
    def check_url(url):
        checked.append(url)
        return url == "https://example.org/"
    monkeypatch.setattr(url_guard, "is_safe_url", check_url)
    monkeypatch.setattr(queue, "_queue", queue.JobQueue())

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/queue/stats")
            assert response.status_code == 200 and response.json()["total"] == 0
            assert (await client.get("/queue/unknown")).status_code == 404
            body = {"url": "https://example.org/", "endpoint": "/scrape"}
            assert (await client.post("/queue/submit", json=body)).status_code == 200
            assert checked == [body["url"]]
            body["payload"] = {"url": "https://denied.example/"}
            assert (await client.post("/queue/submit", json=body)).status_code == 400
    asyncio.run(check())
