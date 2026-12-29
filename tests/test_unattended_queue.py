"""Challenges end the affected job without occupying a worker or retrying."""
import asyncio

import pytest

from crawlrx.queue import JobQueue, JobStatus


@pytest.mark.parametrize("kind", ["blocked", "captcha_required"])
def test_unattended_queue_moves_on(kind, monkeypatch):
    async def run():
        queue = JobQueue()
        queue.MAX_CONCURRENT = 1
        response = {"success": False, "error_type": kind, "error": "Access blocked"}
        calls = []

        async def dispatch(job):
            calls.append(job.job_id)
            if job.job_id != first:
                return {"success": True}
            if kind == "captcha_required":
                from crawlrx import captcha_handoff
                monkeypatch.setattr(captcha_handoff, "get_handoff", captcha_handoff.NoHandoff)
                html = '<div class="g-recaptcha"></div>'
                await captcha_handoff.clear_or_flag(object(), job.url, html, "", response)
            return response

        queue._dispatch_job = dispatch
        queue.start()
        first = queue.submit("/scrape", "https://blocked.example/")
        second = queue.submit("/scrape", "https://allowed.example/")
        try:
            await asyncio.sleep(0)  # Allow thread-safe submission callbacks to publish both jobs.
            await asyncio.wait_for(queue.pending_queue.join(), timeout=2)
            assert calls == [first, second]
            assert queue.get(first).status == JobStatus.FAILED
            assert queue.get(first).attempts == 1
            assert queue.get(first).result == response
            if kind == "captcha_required":
                assert response["captcha"]["kind"] == "recaptcha"
                assert response["captcha"]["handoff"] == "none"
            assert not queue._background_tasks
            assert queue.get(second).status == JobStatus.DONE
        finally:
            await queue.close()

    asyncio.run(run())
