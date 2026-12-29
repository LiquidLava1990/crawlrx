"""Challenges end the affected job without occupying a worker or retrying."""
import asyncio

import pytest

from crawlrx.queue import JobQueue, JobStatus


@pytest.mark.parametrize("kind", ["blocked", "captcha_required"])
def test_unattended_queue_moves_on(kind):
    async def run():
        queue = JobQueue()
        queue.MAX_CONCURRENT = 1
        response = {"success": False, "error_type": kind, "error": "Access blocked"}
        if kind == "captcha_required":
            from crawlrx import captcha_handoff
            page = object()  # No browser interaction is possible.
            url = "https://blocked.example/"
            captcha_handoff.set_handoff(captcha_handoff.NoHandoff())
            try:
                html = '<div class="g-recaptcha"></div>'
                assert await captcha_handoff.clear_or_flag(page, url, html, "", response) is None
                assert response["captcha"]["kind"] == "recaptcha"
                assert response["captcha"]["handoff"] == "none"
            finally:
                captcha_handoff.set_handoff(None)

        async def dispatch(job):
            return response if job.job_id == first else {"success": True}

        queue._dispatch_job = dispatch
        first = queue.submit("/scrape", "https://blocked.example/")
        second = queue.submit("/scrape", "https://allowed.example/")
        try:
            await queue._process_job(first)
            assert queue.get(first).status == JobStatus.FAILED
            assert queue.get(first).attempts == 1
            assert queue.get(first).result == response
            assert not queue._background_tasks
            await queue._process_job(second)
            assert queue.get(second).status == JobStatus.DONE
        finally:
            await queue.close()

    asyncio.run(run())
