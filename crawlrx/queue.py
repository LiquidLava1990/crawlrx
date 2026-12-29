"""queue.py -- Job queue + rate limiter for CrawlRX.

Provides asynchronous job processing with:
- In-memory job queue with background worker
- Per-domain rate limiting (token bucket)
- Job status tracking and retry logic
- REST API for job submission and monitoring
"""

import asyncio
import logging
import threading
import time
import uuid
from enum import Enum
from itertools import islice
from typing import Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator

from ._queue_helpers import (
    DomainRateLimiter,
    JobAttemptOutcome,
    call_local_api,
    execute_job_attempt,
)
from .config import DEFAULT_RATE_LIMIT_RPM, RATE_LIMIT_JITTER

logger = logging.getLogger("crawlrx.queue")
router = APIRouter(prefix="/queue", tags=["queue"])


def _validate_job_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Job URL must not be blank")
    return url.strip()


def _batch_body(url: str, payload: dict) -> dict:
    body = dict(payload)
    urls = body.get("urls")
    if urls is None or urls == []:
        urls = [url]
    if not isinstance(urls, list) or any(not isinstance(item, str) or not item.strip() for item in urls):
        raise ValueError("Batch URLs must be a list of nonblank URL strings")
    body["urls"] = urls
    return body


# ─────────────────────────────────────────────
# Models
# ─────────────────────────────────────────────

class JobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    RETRYING = "retrying"


class Job(BaseModel):
    job_id: str
    status: JobStatus
    endpoint: str  # "/crawl", "/scrape", "/batch"
    url: str  # or first URL for batch
    created_at: float
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    attempts: int = 0
    max_attempts: int = 3
    result: Optional[dict] = None
    error: Optional[str] = None
    elapsed_ms: Optional[int] = None
    payload: Optional[dict] = None  # Store original payload for retries

    model_config = {"from_attributes": True}


class QueueStats(BaseModel):
    pending: int
    running: int
    done: int
    failed: int
    total: int
    max_concurrent: int


class SubmitRequest(BaseModel):
    endpoint: Literal["crawl", "/crawl", "scrape", "/scrape", "batch", "/batch"]
    url: str = Field(..., description="URL to process")
    payload: Optional[dict] = Field(default=None, description="Additional parameters for the endpoint")

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        return _validate_job_url(value)

    @model_validator(mode="after")
    def validate_batch(self) -> "SubmitRequest":
        if self.endpoint in ("batch", "/batch"):
            _batch_body(self.url, self.payload or {})
        return self


class SubmitResponse(BaseModel):
    job_id: str


class JobListResponse(BaseModel):
    jobs: List[Job]
    count: int


# ─────────────────────────────────────────────
# Singletons
# ─────────────────────────────────────────────

_rate_limiter: Optional[DomainRateLimiter] = None
_rate_limiter_lock: threading.Lock = threading.Lock()


def get_rate_limiter() -> DomainRateLimiter:
    """Get the singleton DomainRateLimiter instance."""
    global _rate_limiter
    if _rate_limiter is None:
        with _rate_limiter_lock:
            if _rate_limiter is None:
                _rate_limiter = DomainRateLimiter(
                    DEFAULT_RATE_LIMIT_RPM, RATE_LIMIT_JITTER,
                )
    return _rate_limiter


# ─────────────────────────────────────────────
# Job queue
# ─────────────────────────────────────────────

class JobQueue:
    """Thread-safe in-memory job queue with background worker."""

    MAX_CONCURRENT: int = 5
    MAX_HISTORY: int = 1000

    def __init__(self) -> None:
        self.jobs: Dict[str, Job] = {}
        self._pending_queue: Optional[asyncio.Queue] = None
        self.jobs_lock: threading.Lock = threading.Lock()
        self.semaphore: Optional[asyncio.Semaphore] = None
        self.worker_task: Optional[asyncio.Task] = None
        self.running: bool = False
        self.rate_limiter: DomainRateLimiter = get_rate_limiter()
        self._background_tasks: set = set()
        self._retry_tasks: Dict[str, asyncio.Task] = {}
        self._attempt_tasks: Dict[str, asyncio.Task] = {}
        self._processing_tasks: Dict[str, asyncio.Task] = {}
        self._cancel_requested: set = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._accepting_jobs: bool = True

    @property
    def pending_queue(self) -> asyncio.Queue:
        """Lazy-init asyncio.Queue on first access (requires running event loop)."""
        if self._pending_queue is None:
            self._pending_queue = asyncio.Queue()
        return self._pending_queue

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """Start the background worker task."""
        if self.running:
            return
        outstanding = [self.worker_task, *self._background_tasks, *self._attempt_tasks.values()]
        if any(task is not None and not task.done() for task in outstanding):
            raise RuntimeError("Await queue.close() before restarting workers")
        if loop is None:
            loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            self._pending_queue = None
            with self.jobs_lock:
                for job in self.jobs.values():
                    if job.status == JobStatus.PENDING:
                        self.pending_queue.put_nowait(job.job_id)
        self._loop = loop
        self._accepting_jobs = True
        self.running = True
        self.semaphore = asyncio.Semaphore(self.MAX_CONCURRENT)
        self.worker_task = loop.create_task(self._worker())
        logger.info("[QUEUE] Worker started (max_concurrent=%d)", self.MAX_CONCURRENT)

    def stop(self) -> None:
        """Cancel workers and retries; finish outstanding jobs truthfully."""
        self.running = False
        self._accepting_jobs = False
        if self.worker_task:
            self._cancel_task(self.worker_task)
        for task in list(self._background_tasks):
            self._cancel_task(task)
        for task in list(self._attempt_tasks.values()):
            self._cancel_task(task)
        with self.jobs_lock:
            for job in self.jobs.values():
                if job.status in (JobStatus.PENDING, JobStatus.RUNNING, JobStatus.RETRYING):
                    job.status = JobStatus.FAILED
                    job.error = "Service shutting down"
                    job.completed_at = time.time()
        logger.info("[QUEUE] Worker stopped")

    async def close(self) -> None:
        """Await cancellation before closing shared browser resources."""
        tasks = set(self._background_tasks)
        tasks.update(self._processing_tasks.values())
        tasks.update(self._attempt_tasks.values())
        if self.worker_task:
            tasks.add(self.worker_task)
        self.stop()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        self._retry_tasks.clear()
        while not self.pending_queue.empty():
            self.pending_queue.get_nowait()
            self.pending_queue.task_done()

    def _enqueue_pending(self, job_id: str) -> None:
        """Publish without allocating an untracked coroutine per submission."""
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._publish_pending, job_id)
        else:
            self._publish_pending(job_id)

    def _publish_pending(self, job_id: str) -> None:
        """Skip delayed submissions that were cancelled or stopped before publication."""
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if self._accepting_jobs and job is not None and job.status == JobStatus.PENDING:
                self.pending_queue.put_nowait(job_id)

    def submit(self, endpoint: str, url: str, payload: Optional[dict] = None) -> str:
        """Submit a new job to the queue; return its ``job_id``."""
        url = _validate_job_url(url)
        if endpoint in ("batch", "/batch"):
            _batch_body(url, payload or {})
        job_id = str(uuid.uuid4())[:16]
        job = Job(
            job_id=job_id,
            status=JobStatus.PENDING,
            endpoint=endpoint,
            url=url,
            created_at=time.time(),
            payload=payload or {},
        )
        with self.jobs_lock:
            if not self._accepting_jobs:
                raise RuntimeError("Queue is stopped; start it before submitting jobs")
            self.jobs[job_id] = job
            self._evict_if_needed()
        self._enqueue_pending(job_id)
        logger.info("[QUEUE] Submitted job %s: %s %s", job_id, endpoint, url)
        return job_id

    def _evict_if_needed(self) -> None:
        """Evict oldest non-active jobs if we exceed MAX_HISTORY."""
        if len(self.jobs) <= self.MAX_HISTORY:
            return
        # The locked dictionary records admission order even if wall time
        # rolls back. Collect only victims before changing dictionary size.
        excess = len(self.jobs) - self.MAX_HISTORY
        finished = (key for key, job in self.jobs.items()
                    if job.status in (JobStatus.DONE, JobStatus.FAILED))
        for key in list(islice(finished, excess)):
            del self.jobs[key]

    def get(self, job_id: str) -> Optional[Job]:
        """Get a job snapshot by ID."""
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            return job.model_copy() if job else None

    def list(self, status: Optional[JobStatus] = None, limit: int = 50) -> List[Job]:
        """List jobs, newest first, optionally filtered by status."""
        if limit <= 0:
            return []
        with self.jobs_lock:
            jobs = reversed(self.jobs.values())
            matches = jobs if status is None else (job for job in jobs if job.status == status)
            return [job.model_copy() for job in islice(matches, limit)]

    def stats(self) -> QueueStats:
        """Get queue statistics."""
        counts = {s: 0 for s in JobStatus}
        with self.jobs_lock:
            for job in self.jobs.values():
                counts[job.status] = counts.get(job.status, 0) + 1
            total = len(self.jobs)
        return QueueStats(
            pending=counts[JobStatus.PENDING] + counts[JobStatus.RETRYING],
            running=counts[JobStatus.RUNNING],
            done=counts[JobStatus.DONE],
            failed=counts[JobStatus.FAILED],
            total=total,
            max_concurrent=self.MAX_CONCURRENT,
        )

    def cancel(self, job_id: str) -> bool:
        """Cancel queued work, a retry timer, or an active attempt."""
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if not job or job.status not in (JobStatus.PENDING, JobStatus.RETRYING, JobStatus.RUNNING):
                return False
            job.status = JobStatus.FAILED
            job.completed_at = time.time()
            job.error = "Cancelled by user"
            retry = self._retry_tasks.pop(job_id, None)
            attempt = self._attempt_tasks.get(job_id)
        if retry is not None:
            self._cancel_task(retry)
        if attempt is not None:
            self._cancel_task(attempt)
        return True

    def _cancel_task(self, task: asyncio.Task) -> None:
        """Deliver cancellation on the task's owning loop, including thread callers."""
        loop = task.get_loop()
        if loop.is_running():
            loop.call_soon_threadsafe(self._cancel_once, task)
        else:
            self._cancel_once(task)

    def _cancel_once(self, task: asyncio.Task) -> None:
        """Repeated stop/close calls must not interrupt cancellation cleanup."""
        if task.done() or task in self._cancel_requested:
            return
        self._cancel_requested.add(task)
        task.add_done_callback(self._cancel_requested.discard)
        task.cancel()

    def _forget_retry(self, job_id: str, task: asyncio.Task) -> None:
        self._background_tasks.discard(task)
        with self.jobs_lock:
            if self._retry_tasks.get(job_id) is task:
                self._retry_tasks.pop(job_id)

    async def _worker(self) -> None:
        """Keep a fixed consumer count so a backlog stays in the queue."""
        logger.info("[QUEUE] Worker loop started")
        await asyncio.gather(*(self._consume_jobs() for _ in range(self.MAX_CONCURRENT)))

    async def _consume_jobs(self) -> None:
        while self.running:
            job_id = await self.pending_queue.get()
            try:
                await self._process_job(job_id)
            except Exception as exc:
                # A broken adapter must not permanently remove a consumer.
                logger.exception("[QUEUE] Unexpected failure for job %s", job_id)
                self._fail_running_job(job_id, str(exc) or type(exc).__name__)
            finally:
                self.pending_queue.task_done()

    def _fail_running_job(self, job_id: str, error: str) -> None:
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if job is not None and job.status == JobStatus.RUNNING:
                job.status = JobStatus.FAILED
                job.error = error
                job.completed_at = time.time()

    def _claim_pending_job(self, job_id: str) -> Optional[Job]:
        """Mark a pending job as RUNNING and return its in-place ref, or None."""
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if not job or job.status != JobStatus.PENDING:
                return None
            job.status = JobStatus.RUNNING
            job.started_at = time.time()
            job.attempts += 1
            return self.jobs[job_id].model_copy()

    def _record_outcome(
        self,
        job_id: str,
        outcome: JobAttemptOutcome,
        attempt: Optional[int] = None,
    ) -> None:
        """Apply outcome to the canonical job, scheduling retries on failure."""
        with self.jobs_lock:
            job_ref = self.jobs.get(job_id)
            if job_ref is None or job_ref.status != JobStatus.RUNNING:
                return
            if attempt is not None and job_ref.attempts != attempt:
                return
            job_ref.elapsed_ms = outcome.elapsed_ms
            job_ref.result = outcome.result
            job_ref.error = outcome.error_msg
            if outcome.success:
                job_ref.status = JobStatus.DONE
                job_ref.result = outcome.result
                job_ref.completed_at = time.time()
                logger.info(
                    "[QUEUE] Job %s completed in %dms", job_id, outcome.elapsed_ms,
                )
                return
            blocked = (outcome.result or {}).get("error_type") in ("blocked", "captcha_required")
            if blocked:
                job_ref.result = outcome.result
            if not blocked and job_ref.attempts < job_ref.max_attempts:
                job_ref.status = JobStatus.RETRYING
                logger.warning(
                    "[QUEUE] Job %s failed, scheduling retry (%d/%d)",
                    job_id, job_ref.attempts, job_ref.max_attempts,
                )
                task = asyncio.create_task(self._retry_job(job_id))
                self._background_tasks.add(task)
                self._retry_tasks[job_id] = task
                task.add_done_callback(lambda done: self._forget_retry(job_id, done))
                return
            job_ref.status = JobStatus.FAILED
            job_ref.error = outcome.error_msg or "Max retries exceeded"
            job_ref.completed_at = time.time()
            logger.error(
                "[QUEUE] Job %s failed permanently after %d attempts",
                job_id, job_ref.attempts,
            )

    async def _process_job(self, job_id: str) -> None:
        """Process a single job with retry logic."""
        if self.semaphore is None:
            self.semaphore = asyncio.Semaphore(self.MAX_CONCURRENT)
        async with self.semaphore:
            job = self._claim_pending_job(job_id)
            if job is None:
                return
            logger.info("[QUEUE] Processing job %s (attempt %d)", job_id, job.attempts)
            with self.jobs_lock:
                current = self.jobs.get(job_id)
                if current is None or current.status != JobStatus.RUNNING:
                    return
                task = asyncio.create_task(self._execute_attempt(job))
                self._attempt_tasks[job_id] = task
                self._processing_tasks[job_id] = asyncio.current_task()
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                self._fail_running_job(job_id, "Job processing cancelled")
                raise
            finally:
                if not task.done():
                    self._cancel_task(task)
                    await asyncio.gather(task, return_exceptions=True)
                with self.jobs_lock:
                    if self._attempt_tasks.get(job_id) is task:
                        self._attempt_tasks.pop(job_id)
                        self._processing_tasks.pop(job_id, None)

    async def _execute_attempt(self, job: Job) -> Optional[JobAttemptOutcome]:
        try:
            outcome = await execute_job_attempt(
                dispatch=lambda: self._dispatch_job(job),
                rate_limiter=self.rate_limiter,
                job_url=job.url,
                job_id=job.job_id,
            )
            self._record_outcome(job.job_id, outcome, attempt=job.attempts)
            return outcome
        except asyncio.CancelledError:
            self._fail_running_job(job.job_id, "Job attempt cancelled")
            return None

    async def _retry_job(self, job_id: str, delay: float = 2.0) -> None:
        """Retry a job after a delay."""
        await asyncio.sleep(delay)
        with self.jobs_lock:
            job = self.jobs.get(job_id)
            if not self.running or job is None or job.status != JobStatus.RETRYING:
                return
            job.status = JobStatus.PENDING
        self.pending_queue.put_nowait(job_id)

    async def _dispatch_job(self, job: Job) -> dict:
        """Dispatch job to the appropriate endpoint handler."""
        endpoint = job.endpoint
        payload = job.payload or {}
        url = job.url
        if endpoint in ("/crawl", "crawl"):
            return await self._do_crawl_job(url, payload)
        if endpoint in ("/scrape", "scrape"):
            return await self._do_scrape_job(url, payload)
        if endpoint in ("/batch", "batch"):
            return await self._do_batch_job(url, payload)
        raise ValueError(f"Unknown endpoint: {endpoint}")

    async def _do_crawl_job(self, url: str, payload: dict) -> dict:
        """Execute a crawl job via local /crawl API."""
        body = {**payload, "url": url}
        body.setdefault("extract_text", True)
        body.setdefault("extract_markdown", True)
        return await call_local_api("/crawl", body)

    async def _do_scrape_job(self, url: str, payload: dict) -> dict:
        """Execute a scrape job via local /scrape API."""
        body = {**payload, "url": url}
        return await call_local_api("/scrape", body)

    async def _do_batch_job(self, url: str, payload: dict) -> dict:
        """Process every supplied URL through the real batch endpoint."""
        return await call_local_api("/batch", _batch_body(url, payload))


# ─────────────────────────────────────────────
# Singleton queue accessor
# ─────────────────────────────────────────────

_queue: Optional[JobQueue] = None
_queue_lock: threading.Lock = threading.Lock()


def _try_start_queue(queue: JobQueue) -> None:
    """Start ``queue`` if a running event loop is available."""
    if not queue._accepting_jobs:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    queue.start(loop)


def get_job_queue() -> JobQueue:
    """Get the singleton JobQueue instance."""
    global _queue
    if _queue is None:
        with _queue_lock:
            if _queue is None:
                _queue = JobQueue()
    _try_start_queue(_queue)
    return _queue


# ─────────────────────────────────────────────
# Router endpoints
# ─────────────────────────────────────────────

@router.post("/submit", response_model=SubmitResponse, summary="Submit a new job")
async def queue_submit(request: SubmitRequest) -> SubmitResponse:
    """Submit a new job to the queue."""
    queue = get_job_queue()
    endpoint = request.endpoint
    if not endpoint.startswith("/"):
        endpoint = f"/{endpoint}"
    try:
        job_id = queue.submit(endpoint, request.url, request.payload)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return SubmitResponse(job_id=job_id)


@router.get("/stats", response_model=QueueStats, summary="Queue statistics")
async def queue_stats() -> QueueStats:
    """Get queue statistics: pending, running, done, failed counts."""
    queue = get_job_queue()
    return queue.stats()


@router.get("/{job_id}", response_model=Job, summary="Get job status")
async def queue_get(job_id: str) -> Job:
    """Get the status and result of a job."""
    queue = get_job_queue()
    job = queue.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return job


@router.get("", response_model=JobListResponse, summary="List jobs")
async def queue_list(
    status: Optional[JobStatus] = Query(None, description="Filter by status"),
    limit: int = Query(100, ge=1, le=1000, description="Max jobs to return"),
) -> JobListResponse:
    """List recent jobs, optionally filtered by status."""
    queue = get_job_queue()
    jobs = queue.list(status=status, limit=limit)
    return JobListResponse(jobs=jobs, count=len(jobs))


@router.delete("/{job_id}", summary="Cancel a pending job")
async def queue_cancel(job_id: str) -> dict:
    """Cancel a pending job."""
    queue = get_job_queue()
    cancelled = queue.cancel(job_id)
    if cancelled:
        return {"success": True, "message": f"Job {job_id} cancelled"}
    job = queue.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    raise HTTPException(
        status_code=400,
        detail=f"Job {job_id} cannot be cancelled (status: {job.status})",
    )


# ─────────────────────────────────────────────
# Lifecycle hooks for startup/shutdown
# ─────────────────────────────────────────────

def init_queue() -> None:
    """Initialize the queue on app startup."""
    queue = get_job_queue()
    _try_start_queue(queue)


async def shutdown_queue() -> None:
    """Shutdown the queue on app shutdown."""
    global _queue
    if _queue:
        await _queue.close()
        _queue = None
