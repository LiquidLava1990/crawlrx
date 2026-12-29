"""Regression coverage for queue ownership, recovery, and rate budgets."""
import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from crawlrx import _queue_helpers as helpers
from crawlrx import queue as queue_module


def test_retry_timer_is_cancelled_with_job():
    async def run():
        queue = queue_module.JobQueue()
        queue.running = True
        job_id = queue.submit("/crawl", "https://retry.example/")
        queue._claim_pending_job(job_id)
        queue._record_outcome(job_id, helpers.JobAttemptOutcome(False, 1, None, "offline"))
        timer = queue._retry_tasks[job_id]
        await asyncio.sleep(0)
        assert queue.cancel(job_id)
        await asyncio.gather(timer, return_exceptions=True)
        assert timer.cancelled()
        assert queue.get(job_id).status == queue_module.JobStatus.FAILED
        await queue.close()

    asyncio.run(run())


def test_cancelled_evicted_job_does_not_remove_consumer():
    async def run():
        queue = queue_module.JobQueue()
        queue.MAX_CONCURRENT = queue.MAX_HISTORY = 1
        entered = asyncio.Event()

        async def dispatch(job):
            if job.url.endswith("/first"):
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    return {"success": True}
            return {"success": True}

        queue._dispatch_job = dispatch
        queue.start()
        try:
            first = queue.submit("/crawl", "https://cancel.example/first")
            await asyncio.wait_for(entered.wait(), 1)
            assert queue.cancel(first)
            second = queue.submit("/crawl", "https://cancel.example/second")
            assert queue.get(first) is None
            await asyncio.wait_for(queue.pending_queue.join(), 1)
            assert queue.get(second).status == queue_module.JobStatus.DONE
            assert not queue.worker_task.done()
        finally:
            await queue.close()

    asyncio.run(run())


def test_unexpected_exception_finishes_job_and_preserves_consumer():
    async def run():
        queue = queue_module.JobQueue()
        queue.MAX_CONCURRENT = 1

        async def dispatch(job):
            if job.url.endswith("/broken"):
                raise AttributeError("adapter broke")
            return {"success": True}

        queue._dispatch_job = dispatch
        queue.start()
        try:
            broken = queue.submit("/crawl", "https://adapter.example/broken")
            healthy = queue.submit("/crawl", "https://adapter.example/healthy")
            await asyncio.sleep(0)
            await asyncio.wait_for(queue.pending_queue.join(), 1)
            assert queue.get(broken).status == queue_module.JobStatus.FAILED
            assert queue.get(healthy).status == queue_module.JobStatus.DONE
        finally:
            await queue.close()

    asyncio.run(run())


def test_five_parallel_reservations_have_separate_slots(monkeypatch):
    monkeypatch.setattr(helpers.time, "monotonic", lambda: 100)
    limiter = helpers.DomainRateLimiter(1, 0)
    with ThreadPoolExecutor(max_workers=5) as executor:
        waits = list(executor.map(limiter.acquire, ["https://example.com/"] * 5))
    assert sorted(waits) == [0, 60, 120, 180, 240]


@pytest.mark.parametrize("rpm", [0, -1, float("nan"), float("inf")])
def test_invalid_rates_rejected(rpm):
    with pytest.raises(ValueError):
        helpers.DomainRateLimiter(rpm, 0)


def test_close_drains_pending_jobs_and_allows_restart():
    async def run():
        queue = queue_module.JobQueue()
        old = queue.submit("/crawl", "https://close.example/old")
        await queue.close()
        await asyncio.wait_for(queue.pending_queue.join(), 1)
        assert queue.get(old).status == queue_module.JobStatus.FAILED
        with pytest.raises(RuntimeError, match="stopped"):
            queue.submit("/crawl", "https://close.example/rejected")

        async def dispatch(job):
            return {"success": True}

        queue._dispatch_job = dispatch
        queue.start()
        try:
            fresh = queue.submit("/crawl", "https://close.example/new")
            await asyncio.sleep(0)
            await asyncio.wait_for(queue.pending_queue.join(), 1)
            assert queue.get(fresh).status == queue_module.JobStatus.DONE
        finally:
            await queue.close()

    asyncio.run(run())


@pytest.mark.parametrize("urls", [None, [], ["https://one.example/", "https://two.example/"]])
def test_batch_preserves_nonempty_urls_or_uses_job_url(monkeypatch, urls):
    async def run():
        async def call(path, body):
            assert path == "/batch"
            assert body["urls"] == (urls or ["https://submitted.example/"])
            return {"success": True}

        monkeypatch.setattr(queue_module, "call_local_api", call)
        await queue_module.JobQueue()._do_batch_job("https://submitted.example/", {"urls": urls})

    asyncio.run(run())


@pytest.mark.parametrize("url,payload", [
    ("", None), ("   ", None),
    ("https://valid.example/", {"urls": "https://invalid.example/"}),
    ("https://valid.example/", {"urls": [None]}),
])
def test_invalid_submission_is_rejected_before_queuing(url, payload):
    queue = queue_module.JobQueue()
    with pytest.raises(ValueError):
        queue.submit("/batch", url, payload)
    with pytest.raises(ValueError):
        queue_module.SubmitRequest(endpoint="batch", url=url, payload=payload)
    assert not queue.jobs


def test_stats_can_be_read_during_shutdown(monkeypatch):
    async def run():
        queue = queue_module.JobQueue()
        monkeypatch.setattr(queue_module, "_queue", queue)
        queue.start()
        await asyncio.sleep(0)
        queue.stop()
        assert queue_module.get_job_queue() is queue
        assert (await queue_module.queue_stats()).total == 0
        assert not queue.running
        await queue.close()

    asyncio.run(run())


def test_history_uses_admission_order_and_skips_active_jobs():
    queue = queue_module.JobQueue()
    queue.MAX_HISTORY = 3
    status = queue_module.JobStatus
    for key, state in (("busy", status.RUNNING), ("old", status.DONE),
                       ("new", status.FAILED), ("last", status.DONE)):
        queue.jobs[key] = queue_module.Job(job_id=key, url="https://example.com/",
                                          endpoint="/crawl", created_at=10, status=state)
    with queue.jobs_lock:
        queue._evict_if_needed()
    assert [j.job_id for j in queue.list()] == ["last", "new", "busy"]
    assert [j.job_id for j in queue.list(status.RUNNING, limit=1)] == ["busy"]
    assert queue.list(limit=0) == []
    queue.list(limit=1)[0].status = status.RUNNING
    assert queue.get("last").status == status.DONE
