"""
Background jobs on a Redis-backed queue (replaces the old in-memory
`queue.Queue` + threads, which lost every queued job on restart and couldn't
be shared between gunicorn workers).

Producers:
    - `enqueue(name, payload)` for fire-and-forget work with no database write
      attached.
    - `tasks.outbox.stage(session, name, payload)` for work that must happen
      if and only if the surrounding database transaction commits.
"""

from __future__ import annotations

import atexit
import logging

from .queue import Job, PermanentJobError, RedisQueue
from .registry import get_job, job

Log = logging.getLogger(__name__)

_queue: RedisQueue | None = None
_worker = None


def get_queue() -> RedisQueue:
    global _queue
    if _queue is None:
        from database import redis_client
        from settings import Settings

        _queue = RedisQueue(redis_client, name=Settings.QUEUE_NAME)
    return _queue


def set_queue(queue: RedisQueue | None) -> None:
    """Swap the process-wide queue (tests)."""
    global _queue
    _queue = queue


def enqueue(
    name: str,
    payload: dict | None = None,
    *,
    idempotency_key: str | None = None,
    delay: float = 0,
) -> str | None:
    from settings import Settings

    spec = get_job(name)
    return get_queue().enqueue(
        name,
        payload or {},
        idempotency_key=idempotency_key,
        max_attempts=spec.max_attempts if spec else Settings.JOB_MAX_ATTEMPTS,
        delay=delay,
    )


def start_worker():
    """Start an in-process worker when Settings.WORKER_IN_PROCESS is true."""
    global _worker
    from constant import BACKGROUND_TASK_NUMBER_OF_THREADS
    from settings import Settings

    from .worker import Worker

    if not Settings.WORKER_IN_PROCESS:
        Log.info("In-process worker disabled; run `python -m tasks.worker`")
        return None
    if _worker is not None:
        return _worker
    _worker = Worker(get_queue(), concurrency=BACKGROUND_TASK_NUMBER_OF_THREADS)
    _worker.start()
    atexit.register(stop_worker)
    return _worker


def stop_worker(timeout: float = 10.0) -> None:
    global _worker
    if _worker is not None:
        _worker.stop(timeout=timeout)
        _worker = None


__all__ = (
    "Job",
    "PermanentJobError",
    "RedisQueue",
    "enqueue",
    "get_queue",
    "job",
    "set_queue",
    "start_worker",
    "stop_worker",
)
