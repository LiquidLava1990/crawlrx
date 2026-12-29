"""Deterministic ranking, extraction and scheduling checks."""
import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from crawlrx import _search_cache as cache, _search_fusion_helpers as fusion
from crawlrx import _search_deep_scoring as scoring, _search_parsers as parsers
from crawlrx import _utils_async as bridge, _utils_metadata as metadata


def test_query_case():
    def key(q):
        return cache.make_cache_key(q, "web", 10, None, None)
    assert key("a OR b") != key("a or b")
    assert key("  a OR b") == key("a OR b")


def test_source_ranking():
    assert fusion._trust_boost("https://bitmap.org") == 0
    assert fusion._trust_boost("https://example.org/?q=github.com") == 0
    assert fusion._trust_boost("https://en.wikipedia.org:443/") == .15
    assert scoring.domain_authority_score("https://agency.gov:443/news") == 1
    assert scoring.domain_authority_score("https://docs.python.org./") == .7


def test_date_precision():
    assert scoring.freshness_score("31 days ago") == .3
    assert scoring.freshness_score("1 day ago") == .95
    assert scoring.freshness_score("1" * 5000 + " days") == .5
    assert scoring.freshness_score("2099") == .5
    assert scoring.freshness_score("id420219") == .5


def test_provider_links():
    assert not parsers._is_google_internal("https://example.com/search?q=google.com")
    assert parsers._is_google_internal("http://www.google.com/search")
    assert not parsers._is_google_internal("https://www.google.com.example.org/")


def test_card_reads_bounded_and_ordered():
    class Page:
        async def query_selector_all(self, selector):
            return list(range(10))

    live = peak = 0

    async def read(index):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.001 if index % 2 == 0 else 0)
        live -= 1
        return {"url": str(index // 2), "id": index}

    rows = asyncio.run(parsers._run_parse_loop(Page(), ("a",), read, "fixture"))
    assert peak == 4
    assert [r["id"] for r in rows] == [0, 2, 4, 6, 8]
    assert [r["position"] for r in rows] == [1, 2, 3, 4, 5]


def test_metadata_mixed_case_empty_and_multi_rel():
    data = metadata.extract_metadata("""
    <meta name="description" content=" "><meta name="Description" content=" Story ">
    <meta property="OG:Title" content="Example"><meta property="og:title" content="duplicate">
    <link rel="alternate Canonical" href="/a"><link rel="Shortcut ICON" href="/b">
    <title>Title</title><p>Body</p>""", "https://example.org")
    assert data["title"] == "Title"
    assert data["description"] == "Story"
    assert data["og_title"] == "Example"
    assert data["canonical"] == "https://example.org/a"
    assert data["favicon"] == "https://example.org/b"


@pytest.mark.parametrize("value", ["oops", "-2", "0", ""])
def test_invalid_worker_env(monkeypatch, value):
    monkeypatch.setenv("CRAWLRX_WORKERS", value)
    assert bridge._worker_count() == 4


def test_timeout_does_not_starve_normal_work(monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def block():
        started.set()
        release.wait(3)

    async def check():
        with pytest.raises(asyncio.TimeoutError):
            await bridge.run_sync_with_timeout(block, timeout_seconds=0)
        assert not started.is_set()
        with pytest.raises(asyncio.TimeoutError):
            await bridge.run_sync_with_timeout(block, timeout_seconds=.1)
        assert started.is_set()
        assert await asyncio.wait_for(bridge.run_sync(lambda: 42), .5) == 42

    with ThreadPoolExecutor(max_workers=1) as regular, ThreadPoolExecutor(max_workers=1) as timed:
        monkeypatch.setattr(bridge, "_executor", regular)
        monkeypatch.setattr(bridge, "_timed_executor", timed)
        try:
            asyncio.run(check())
        finally:
            release.set()
