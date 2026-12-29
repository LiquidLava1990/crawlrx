"""Bounded Chromium reuse with an exclusive browser lease per request.

Contexts are closed before reuse so cookies, pages and permissions cannot
carry between requests. Failed browsers and long-lived workers are recycled.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any, Optional

from ._scraper_helpers import playwright_exception_types

from .captcha_handoff import browser_headless

logger = logging.getLogger("crawlrx.browser_pool")
_POOL_SIZE = max(1, int(os.getenv("CRAWLRX_BROWSER_POOL", "2")))
_MAX_USES = max(1, int(os.getenv("CRAWLRX_BROWSER_MAX_USES", "100")))
_ACQUIRE_TIMEOUT = max(1.0, float(os.getenv("CRAWLRX_BROWSER_ACQUIRE_TIMEOUT", "30")))
_LAUNCH_ARGS = ["--no-sandbox", "--disable-dev-shm-usage"]
_CLEANUP_EXCEPTIONS = playwright_exception_types()


@dataclass(eq=False)
class _Worker:
    playwright: Any
    browser: Any
    headless: bool
    uses: int = 0


@dataclass(eq=False)
class BrowserLease:
    pool: BrowserPool
    worker: _Worker
    released: bool = False


BrowserSlot = Optional[BrowserLease]


async def _dispose(worker: _Worker) -> None:
    try:
        await worker.browser.close()
    except _CLEANUP_EXCEPTIONS as exc:
        logger.debug("Browser close failed: %s", exc)
    finally:
        try:
            await worker.playwright.stop()
        except _CLEANUP_EXCEPTIONS as exc:
            logger.debug("Playwright stop failed: %s", exc)


class BrowserPool:
    def __init__(self, size: int = _POOL_SIZE, max_uses: int = _MAX_USES,
                 acquire_timeout: float = _ACQUIRE_TIMEOUT) -> None:
        if size < 1 or max_uses < 1 or acquire_timeout <= 0:
            raise ValueError("Browser pool limits must be positive")
        self.loop = asyncio.get_running_loop()
        self.max_uses = max_uses
        self.acquire_timeout = acquire_timeout
        self._idle: asyncio.Queue = asyncio.LifoQueue(size)
        for _ in range(size):
            self._idle.put_nowait(None)
        self._workers: set[_Worker] = set()
        self._closed = False

    async def acquire(self) -> tuple[Any, BrowserLease]:
        if self._closed:
            raise RuntimeError("Browser pool is closed")
        worker = await asyncio.wait_for(self._idle.get(), self.acquire_timeout)
        playwright = None
        try:
            if self._closed:
                raise RuntimeError("Browser pool is closed")
            headless = browser_headless()
            if worker is not None and (worker.headless != headless or not worker.browser.is_connected()):
                self._workers.discard(worker)
                await _dispose(worker)
                worker = None
            if worker is None:
                from playwright.async_api import async_playwright
                playwright = await async_playwright().start()
                browser = await playwright.chromium.launch(headless=headless, args=_LAUNCH_ARGS)
                worker = _Worker(playwright, browser, headless)
                if self._closed:
                    raise RuntimeError("Browser pool is closed")
                self._workers.add(worker)
            worker.uses += 1
            return worker.browser, BrowserLease(self, worker)
        except BaseException:
            # Cancellation during launch must return capacity and stop the driver.
            try:
                if worker is not None:
                    self._workers.discard(worker)
                    await asyncio.shield(_dispose(worker))
                elif playwright is not None:
                    await asyncio.shield(playwright.stop())
            finally:
                self._idle.put_nowait(None)
            raise

    async def release(self, lease: BrowserLease) -> None:
        if lease.released:
            return
        lease.released = True
        worker = lease.worker
        reusable = False
        try:
            for context in list(worker.browser.contexts):
                await context.close()
            reusable = (worker.headless and not self._closed and worker.uses < self.max_uses
                        and not worker.browser.contexts and worker.browser.is_connected())
        except _CLEANUP_EXCEPTIONS as exc:
            logger.debug("Discarding browser after context cleanup failed: %s", exc)
            reusable = False
        finally:
            try:
                if not reusable:
                    self._workers.discard(worker)
                    await _dispose(worker)
            finally:
                self._idle.put_nowait(worker if reusable else None)

    async def close(self) -> None:
        self._closed = True
        workers = list(self._workers)
        self._workers.clear()
        for worker in workers:
            await _dispose(worker)

    def stats(self) -> dict:
        """Snapshot on the owning event loop; unused slots are not browsers."""
        return {
            "capacity": self._idle.maxsize,
            "available_slots": self._idle.qsize() if not self._closed else 0,
            "busy_slots": self._idle.maxsize - self._idle.qsize() if not self._closed else 0,
            "connected_browsers": sum(w.browser.is_connected() for w in self._workers),
            "max_uses": self.max_uses,
            "acquire_timeout_seconds": self.acquire_timeout,
        }


_pool: Optional[BrowserPool] = None


def get_browser_pool_stats() -> dict:
    if _pool is not None:
        return _pool.stats()
    return {"capacity": _POOL_SIZE, "available_slots": _POOL_SIZE, "busy_slots": 0,
            "connected_browsers": 0, "max_uses": _MAX_USES,
            "acquire_timeout_seconds": _ACQUIRE_TIMEOUT}


async def get_browser() -> tuple[Any, BrowserSlot]:
    global _pool
    if _pool is None or _pool.loop is not asyncio.get_running_loop():
        _pool = BrowserPool()
    return await _pool.acquire()


async def release_browser(slot: BrowserSlot) -> None:
    if slot is not None:
        # Complete cleanup and return capacity even when the request is cancelled.
        await asyncio.shield(slot.pool.release(slot))


async def shutdown_browser_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
