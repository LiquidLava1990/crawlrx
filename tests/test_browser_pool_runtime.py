"""Browser capacity, cancellation and session isolation regressions."""
import asyncio
import os
from types import SimpleNamespace

import pytest

from crawlrx.browser_pool import BrowserPool, release_browser


class FakeContext:
    def __init__(self, browser):
        self.browser = browser

    async def close(self):
        self.browser.contexts.remove(self)


class FakeBrowser:
    def __init__(self):
        self.contexts = []
        self.connected = True

    def is_connected(self):
        return self.connected

    async def new_context(self):
        context = FakeContext(self)
        self.contexts.append(context)
        return context

    async def close(self):
        self.connected = False


@pytest.fixture
def drivers(monkeypatch):
    monkeypatch.setattr("crawlrx.browser_pool.browser_headless", lambda: True)
    created = []

    class Driver:
        def __init__(self):
            self.stopped = False
            self.fail = False
            self.chromium = self
            self.browser = FakeBrowser()

        async def start(self):
            return self

        async def launch(self, **kwargs):
            if self.fail:
                raise RuntimeError("launch failed")
            return self.browser

        async def stop(self):
            self.stopped = True

    def factory():
        driver = Driver()
        created.append(driver)
        return driver

    import playwright.async_api
    monkeypatch.setattr(playwright.async_api, "async_playwright", factory)
    return created


def test_reuse_closes_all_request_contexts(drivers):
    async def scenario():
        pool = BrowserPool(size=1)
        browser, lease = await pool.acquire()
        await browser.new_context()
        await release_browser(lease)
        again, lease2 = await pool.acquire()
        assert again is browser
        assert again.contexts == []
        assert len(drivers) == 1
        await release_browser(lease2)
        await pool.close()
        assert drivers[0].stopped
    asyncio.run(scenario())


def test_capacity_timeout_and_double_release(drivers):
    async def scenario():
        pool = BrowserPool(size=1, acquire_timeout=0.01)
        _, lease = await pool.acquire()
        with pytest.raises(TimeoutError):
            await pool.acquire()
        await release_browser(None)
        await release_browser(lease)
        await release_browser(lease)
        _, next_lease = await pool.acquire()
        with pytest.raises(TimeoutError):
            await pool.acquire()
        await release_browser(next_lease)
        await pool.close()
    asyncio.run(scenario())


def test_failed_launch_stops_driver_and_returns_capacity(drivers, monkeypatch):
    async def scenario():
        import playwright.async_api
        original = playwright.async_api.async_playwright

        def fail_factory():
            driver = original()
            driver.fail = True
            return driver

        pool = BrowserPool(size=1)
        monkeypatch.setattr(playwright.async_api, "async_playwright", fail_factory)
        with pytest.raises(RuntimeError, match="launch failed"):
            await pool.acquire()
        assert drivers[0].stopped
        monkeypatch.setattr(playwright.async_api, "async_playwright", original)
        _, lease = await pool.acquire()
        await release_browser(lease)
        await pool.close()
    asyncio.run(scenario())


def test_cancelled_launch_returns_capacity(drivers, monkeypatch):
    async def scenario():
        import playwright.async_api
        original = playwright.async_api.async_playwright
        launching = asyncio.Event()

        async def slow_launch(**kwargs):
            launching.set()
            await asyncio.Event().wait()

        def slow_factory():
            driver = original()
            driver.chromium = SimpleNamespace(launch=slow_launch)
            return driver

        monkeypatch.setattr(playwright.async_api, "async_playwright", slow_factory)
        pool = BrowserPool(size=1)
        task = asyncio.create_task(pool.acquire())
        await launching.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert drivers[0].stopped
        monkeypatch.setattr(playwright.async_api, "async_playwright", original)
        _, lease = await pool.acquire()
        await release_browser(lease)
        await pool.close()
    asyncio.run(scenario())


def test_recycle_used_and_disconnected_browsers(drivers):
    async def scenario():
        pool = BrowserPool(size=1, max_uses=2)
        for _ in range(2):
            _, lease = await pool.acquire()
            await release_browser(lease)
        assert drivers[0].stopped
        browser, lease = await pool.acquire()
        await release_browser(lease)
        browser.connected = False
        _, lease = await pool.acquire()
        assert drivers[1].stopped
        assert len(drivers) == 3
        await release_browser(lease)
        await pool.close()
        with pytest.raises(RuntimeError, match="closed"):
            await pool.acquire()
    asyncio.run(scenario())


def test_cancelled_release_finishes_context_cleanup(drivers):
    async def scenario():
        pool = BrowserPool(size=1)
        browser, lease = await pool.acquire()
        context = await browser.new_context()
        entered = asyncio.Event()
        finish = asyncio.Event()
        original = context.close

        async def slow_close():
            entered.set()
            await finish.wait()
            await original()

        context.close = slow_close
        task = asyncio.create_task(release_browser(lease))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        finish.set()
        again, next_lease = await pool.acquire()
        assert again is browser
        assert browser.contexts == []
        await release_browser(next_lease)
        await pool.close()
    asyncio.run(scenario())


@pytest.mark.skipif(os.getenv("CRAWLRX_LIVE_BROWSER_TEST") != "1", reason="Requires installed Chromium")
def test_real_chromium_isolation_concurrency_and_recovery():
    async def scenario():
        pool = BrowserPool(size=2, max_uses=20)
        try:
            browser, lease = await pool.acquire()
            context = await browser.new_context()
            await context.add_cookies([{"name": "secret", "value": "request-a", "url": "https://example.com"}])
            await context.new_page()
            await release_browser(lease)
            again, lease = await pool.acquire()
            assert again is browser
            assert again.contexts == []
            context = await again.new_context()
            assert await context.cookies("https://example.com") == []
            await release_browser(lease)
            active = 0
            peak = 0

            async def request(index):
                nonlocal active, peak
                browser, lease = await pool.acquire()
                active += 1
                peak = max(peak, active)
                try:
                    context = await browser.new_context()
                    page = await context.new_page()
                    await page.set_content(f"<h1>request-{index}</h1>")
                    assert await page.inner_text("h1") == f"request-{index}"
                    await asyncio.sleep(0.02)
                finally:
                    active -= 1
                    await release_browser(lease)

            await asyncio.gather(*(request(index) for index in range(8)))
            assert peak == 2
            assert len(pool._workers) == 2
            browser, lease = await pool.acquire()
            await browser.close()
            await release_browser(lease)
            recovered, lease = await pool.acquire()
            assert recovered.is_connected()
            await release_browser(lease)
        finally:
            await pool.close()
    asyncio.run(scenario())


def test_visible_handoff_never_reuses_a_browser(drivers, monkeypatch):
    async def scenario():
        pool = BrowserPool(size=1)
        _, lease = await pool.acquire()
        await release_browser(lease)
        monkeypatch.setattr("crawlrx.browser_pool.browser_headless", lambda: False)
        _, lease = await pool.acquire()
        assert drivers[0].stopped
        await release_browser(lease)
        assert drivers[1].stopped
        await pool.close()
    asyncio.run(scenario())
