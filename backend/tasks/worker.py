"""
Worker process for the Redis job queue.

Run standalone (recommended in production):

    python -m tasks.worker --concurrency 4

or in-process from the web app when Settings.WORKER_IN_PROCESS is true.

Each worker runs:
- N consumer threads that reserve and execute jobs,
- one heartbeat thread, so a consumer stuck in a long job isn't reaped,
- one scheduler thread that promotes due retries, requeues jobs of dead
  consumers and enqueues periodic jobs. Periodic jobs use a Redis SET NX
  slot per interval, so a fleet of workers enqueues each tick once.

SIGTERM / SIGINT trigger a graceful shutdown: consumers stop taking new jobs,
finish the job in hand and exit. A job cut off by a hard kill stays in the
consumer's processing list and is redelivered by the reaper.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import threading
import time
import traceback
import uuid
from dataclasses import dataclass

from .queue import Job, PermanentJobError, RedisQueue
from .registry import get_job

Log = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 5.0  # seconds
CONSUMER_STALE_AFTER = 60.0  # seconds without heartbeat before jobs are reclaimed
SCHEDULER_TICK = 1.0  # seconds


@dataclass(frozen=True)
class PeriodicJob:
    name: str
    interval: int  # seconds
    payload: dict | None = None


def default_periodic_jobs() -> list[PeriodicJob]:
    from settings import Settings

    return [
        PeriodicJob("counters.flush", Settings.COUNTER_FLUSH_INTERVAL),
        PeriodicJob("outbox.relay", Settings.OUTBOX_RELAY_INTERVAL),
        PeriodicJob("counters.reconcile", Settings.COUNTER_RECONCILE_INTERVAL),
        PeriodicJob("maintenance.cleanup", 24 * 60 * 60),
    ]


class Worker:
    def __init__(
        self,
        queue: RedisQueue,
        concurrency: int = 1,
        *,
        worker_id: str | None = None,
        poll_timeout: float = 1.0,
        periodic_jobs: list[PeriodicJob] | None = None,
        run_scheduler: bool = True,
    ):
        self.queue = queue
        self.concurrency = max(1, concurrency)
        self.worker_id = worker_id or (
            f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"
        )
        self.poll_timeout = poll_timeout
        self.periodic_jobs = (
            periodic_jobs if periodic_jobs is not None else default_periodic_jobs()
        )
        self.run_scheduler = run_scheduler
        self.consumer_ids = [f"{self.worker_id}:{i}" for i in range(self.concurrency)]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # Job execution ----------------------------------------------------
    def process(self, consumer_id: str, raw: str, job: Job) -> str:
        """
        Run one reserved job. Returns "done", "skipped" (already completed),
        "retry" or "dead".
        """
        if self.queue.is_done(job):
            self.queue.ack(consumer_id, raw, job)
            Log.debug(f"Job {job.name} {job.id} skipped (already completed)")
            return "skipped"
        spec = get_job(job.name)
        if spec is None:
            self.queue.fail(
                consumer_id, raw, job, f"Unknown job {job.name!r}", permanent=True
            )
            Log.error(f"Job {job.name} {job.id} moved to dead letter: unknown job")
            return "dead"
        started = time.perf_counter()
        Log.info(
            f"Job {job.name} {job.id} starting (attempt {job.attempts}/{job.max_attempts})"
        )
        try:
            spec.func(**job.payload)
        except PermanentJobError as e:
            self.queue.fail(consumer_id, raw, job, repr(e), permanent=True)
            elapsed = (time.perf_counter() - started) * 1000
            Log.error(
                f"Job {job.name} {job.id} permanent failure after {elapsed:.1f}ms: {e!r}"
            )
            return "dead"
        except Exception as e:
            outcome = self.queue.fail(
                consumer_id, raw, job, "".join(traceback.format_exception(e))
            )
            elapsed = (time.perf_counter() - started) * 1000
            log = Log.error if outcome == "dead" else Log.warning
            log(
                f"Job {job.name} {job.id} failed after {elapsed:.1f}ms "
                f"(attempt {job.attempts}/{job.max_attempts}, outcome: {outcome}): {e!r}"
            )
            return outcome
        self.queue.ack(consumer_id, raw, job)
        elapsed = (time.perf_counter() - started) * 1000
        Log.info(f"Job {job.name} {job.id} completed in {elapsed:.1f}ms")
        return "done"

    def drain(self, max_jobs: int = 10_000, include_delayed: bool = False) -> int:
        """
        Run jobs on the calling thread until the queue is empty. For tests and
        one-off scripts. With include_delayed, pending retries run right away.
        """
        import tasks.jobs  # noqa: F401  registers handlers

        consumer_id = self.consumer_ids[0]
        self.queue.heartbeat([consumer_id])
        processed = 0
        while processed < max_jobs:
            if include_delayed:
                self.queue.promote_due(now=float("inf"))
            item = self.queue.reserve(consumer_id, timeout=None)
            if item is None:
                break
            self.process(consumer_id, *item)
            processed += 1
        self.queue.unregister([consumer_id])
        return processed

    # Threads ----------------------------------------------------------
    def _consume(self, consumer_id: str) -> None:
        while not self._stop.is_set():
            try:
                item = self.queue.reserve(consumer_id, timeout=self.poll_timeout)
            except Exception as e:
                Log.error(f"Queue reserve failed: {e!r}")
                self._stop.wait(1.0)
                continue
            if item is None:
                continue
            try:
                self.process(consumer_id, *item)
            except Exception as e:
                # Redis failed while recording the outcome. The job stays in
                # the processing list and the reaper redelivers it.
                Log.error(f"Could not record job outcome: {e!r}")
                self._stop.wait(1.0)

    def _heartbeat(self) -> None:
        while not self._stop.is_set():
            try:
                self.queue.heartbeat(self.consumer_ids)
            except Exception as e:
                Log.warning(f"Heartbeat failed: {e!r}")
            self._stop.wait(HEARTBEAT_INTERVAL)

    def tick_scheduler(self) -> None:
        """One scheduler pass. Safe to run on many workers at once."""
        self.queue.promote_due()
        redis = self.queue.redis
        if redis.set(f"{self.queue.k_pending}:reaper-lock", "1", nx=True, ex=15):
            self.queue.requeue_orphans(stale_after=CONSUMER_STALE_AFTER)
        for periodic in self.periodic_jobs:
            slot = f"{self.queue.k_pending}:periodic:{periodic.name}"
            if redis.set(slot, "1", nx=True, ex=max(1, periodic.interval)):
                self.queue.enqueue(periodic.name, periodic.payload or {})

    def _schedule(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick_scheduler()
            except Exception as e:
                Log.warning(f"Scheduler tick failed: {e!r}")
            self._stop.wait(SCHEDULER_TICK)

    def start(self) -> None:
        """Start consumer, heartbeat and scheduler threads and return."""
        import tasks.jobs  # noqa: F401  registers handlers

        self._stop.clear()
        self.queue.heartbeat(self.consumer_ids)
        targets = [(self._heartbeat, ())]
        targets += [(self._consume, (cid,)) for cid in self.consumer_ids]
        if self.run_scheduler:
            targets.append((self._schedule, ()))
        for target, args in targets:
            t = threading.Thread(target=target, args=args, daemon=True)
            t.start()
            self._threads.append(t)
        Log.info(
            f"Worker {self.worker_id} started: {self.concurrency} consumer(s) "
            f"on queue {self.queue.name!r}"
        )

    def stop(self, timeout: float = 30.0) -> None:
        """Stop taking jobs, wait up to `timeout` seconds for running ones."""
        self._stop.set()
        deadline = time.monotonic() + timeout
        for t in self._threads:
            t.join(max(0.0, deadline - time.monotonic()))
        alive = [t for t in self._threads if t.is_alive()]
        if alive:
            Log.warning(
                f"{len(alive)} worker thread(s) still busy at shutdown; their "
                "jobs will be redelivered"
            )
        else:
            try:
                self.queue.unregister(self.consumer_ids)
            except Exception:
                pass
        self._threads = []
        Log.info(f"Worker {self.worker_id} stopped")

    def run_forever(self, shutdown_timeout: float = 30.0) -> None:
        """Start, block until SIGTERM/SIGINT, then shut down gracefully."""

        def _signal(signum, _frame):
            Log.info(f"Received signal {signum}, shutting down")
            self._stop.set()

        signal.signal(signal.SIGTERM, _signal)
        signal.signal(signal.SIGINT, _signal)
        self.start()
        while not self._stop.is_set():
            self._stop.wait(1.0)
        self.stop(timeout=shutdown_timeout)


def main(argv: list[str] | None = None) -> None:
    from constant import BACKGROUND_TASK_NUMBER_OF_THREADS

    from tasks import get_queue

    parser = argparse.ArgumentParser(description="Run the background job worker")
    parser.add_argument(
        "--concurrency", type=int, default=BACKGROUND_TASK_NUMBER_OF_THREADS
    )
    parser.add_argument("--no-scheduler", action="store_true")
    parser.add_argument("--shutdown-timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO)
    Worker(
        get_queue(),
        concurrency=args.concurrency,
        run_scheduler=not args.no_scheduler,
    ).run_forever(shutdown_timeout=args.shutdown_timeout)


if __name__ == "__main__":
    main()
