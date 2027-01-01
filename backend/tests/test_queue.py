"""Unit tests for the Redis queue and worker. Redis only, no database."""

import threading
import time

import pytest

from tasks.queue import Job, PermanentJobError, RedisQueue, backoff_seconds
from tasks.registry import job
from tasks.worker import PeriodicJob, Worker

CALLS: list = []


@job("test.ok")
def _ok(value=None):
    CALLS.append(("ok", value))


@job("test.flaky", max_attempts=3)
def _flaky(fail_times: int, key: str):
    CALLS.append(("flaky", key))
    if sum(1 for c in CALLS if c == ("flaky", key)) <= fail_times:
        raise RuntimeError("transient")


@job("test.permanent")
def _permanent():
    CALLS.append(("permanent", None))
    raise PermanentJobError("bad payload")


@job("test.slow")
def _slow(seconds: float):
    time.sleep(seconds)
    CALLS.append(("slow", seconds))


@pytest.fixture(autouse=True)
def _reset_calls():
    CALLS.clear()


@pytest.fixture
def q(redis_client):
    return RedisQueue(redis_client, name="unit")


def _worker(q, **kw):
    return Worker(q, periodic_jobs=[], **kw)


def test_enqueue_reserve_ack_round_trip(q, redis_client):
    job_id = q.enqueue("test.ok", {"value": 1})
    assert q.stats()["pending"] == 1

    raw, job_ = q.reserve("c1", timeout=None)
    assert job_.id == job_id and job_.payload == {"value": 1}
    assert redis_client.llen(q.processing_key("c1")) == 1  # held, not lost

    q.ack("c1", raw, job_)
    assert redis_client.llen(q.processing_key("c1")) == 0
    assert q.is_done(job_)


def test_idempotency_key_drops_duplicate_enqueue(q):
    assert q.enqueue("test.ok", {}, idempotency_key="evt-1") is not None
    assert q.enqueue("test.ok", {}, idempotency_key="evt-1") is None
    assert q.enqueue("test.ok", {}, idempotency_key="evt-2") is not None
    assert q.stats()["pending"] == 2


def test_idempotency_key_released_when_push_fails(q, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(q.redis, "lpush", boom)
    with pytest.raises(ConnectionError):
        q.enqueue("test.ok", {}, idempotency_key="evt-x")
    monkeypatch.undo()
    # A later retry of the same enqueue must not be swallowed as a duplicate
    assert q.enqueue("test.ok", {}, idempotency_key="evt-x") is not None


def test_worker_runs_job_and_marks_done(q):
    q.enqueue("test.ok", {"value": "a"})
    assert _worker(q).drain() == 1
    assert CALLS == [("ok", "a")]
    assert q.stats() == {"pending": 0, "delayed": 0, "dead": 0, "consumers": 0}


def test_redelivered_completed_job_is_skipped(q):
    """Crash after the handler succeeded but before LREM: no second run."""
    q.enqueue("test.ok", {"value": "once"})
    raw, job_ = q.reserve("c1", timeout=None)
    _ok(**job_.payload)
    q.redis.set(q.done_key(job_.id), "1")  # handler finished, ack never happened
    q.redis.lmove(q.processing_key("c1"), q.k_pending, "RIGHT", "RIGHT")

    assert _worker(q).drain() == 1
    assert CALLS == [("ok", "once")]


def test_failed_job_is_retried_with_backoff_then_succeeds(q):
    q.enqueue("test.flaky", {"fail_times": 2, "key": "k"}, max_attempts=3)
    w = _worker(q)

    w.drain()  # attempt 1 fails -> delayed
    stats = q.stats()
    assert stats["pending"] == 0 and stats["delayed"] == 1
    # Not due yet
    assert q.promote_due() == 0

    w.drain(include_delayed=True)  # attempts 2 (fail) and 3 (ok)
    assert CALLS.count(("flaky", "k")) == 3
    assert q.stats()["dead"] == 0 and q.stats()["delayed"] == 0


def test_job_goes_to_dead_letter_after_max_attempts(q):
    q.enqueue("test.flaky", {"fail_times": 99, "key": "d"}, max_attempts=3)
    _worker(q).drain(include_delayed=True)

    assert CALLS.count(("flaky", "d")) == 3  # bounded, no infinite retry
    dead = q.dead_jobs()
    assert len(dead) == 1
    assert dead[0].attempts == 3
    assert "transient" in dead[0].last_error
    assert dead[0].failed_at is not None


def test_permanent_error_skips_retries(q):
    q.enqueue("test.permanent", {})
    _worker(q).drain(include_delayed=True)
    assert CALLS == [("permanent", None)]
    assert len(q.dead_jobs()) == 1


def test_unknown_job_goes_to_dead_letter(q):
    q.enqueue("does.not.exist", {})
    _worker(q).drain()
    dead = q.dead_jobs()
    assert len(dead) == 1 and "Unknown job" in dead[0].last_error


def test_malformed_payload_goes_to_dead_letter(q, redis_client):
    redis_client.lpush(q.k_pending, "{not json")
    assert q.reserve("c1", timeout=None) is None
    assert redis_client.llen(q.k_dead) == 1
    assert redis_client.llen(q.processing_key("c1")) == 0


def test_retry_dead_requeues_with_fresh_budget(q):
    q.enqueue("test.flaky", {"fail_times": 3, "key": "r"}, max_attempts=3)
    w = _worker(q)
    w.drain(include_delayed=True)
    assert len(q.dead_jobs()) == 1

    assert q.retry_dead() == 1
    w.drain(include_delayed=True)
    assert CALLS.count(("flaky", "r")) == 4
    assert q.stats()["dead"] == 0


def test_orphaned_jobs_of_dead_consumer_are_requeued(q, redis_client):
    q.enqueue("test.ok", {"value": "orphan"})
    q.heartbeat(["dead-consumer"])
    q.reserve("dead-consumer", timeout=None)  # consumer crashes holding it
    redis_client.zadd(q.k_consumers, {"dead-consumer": time.time() - 120})

    assert q.requeue_orphans(stale_after=60) == 1
    # Redelivery counts as an attempt and goes through the retry schedule
    assert q.stats()["delayed"] == 1
    _worker(q).drain(include_delayed=True)
    assert CALLS == [("ok", "orphan")]


def test_live_consumer_jobs_are_not_reaped(q):
    q.enqueue("test.ok", {})
    q.heartbeat(["alive"])
    q.reserve("alive", timeout=None)
    assert q.requeue_orphans(stale_after=60) == 0


def test_poison_job_that_kills_workers_ends_dead(q, redis_client):
    q.enqueue("test.ok", {}, max_attempts=2)
    for _ in range(2):
        q.promote_due(now=float("inf"))
        q.heartbeat(["crashy"])
        q.reserve("crashy", timeout=None)
        redis_client.zadd(q.k_consumers, {"crashy": 0})
        q.requeue_orphans(stale_after=60)
    assert len(q.dead_jobs()) == 1


def test_backoff_grows_and_is_capped():
    assert 1.0 <= backoff_seconds(1) <= 2.0
    assert 4.0 <= backoff_seconds(3) <= 8.0
    assert backoff_seconds(50) <= 300.0


def test_job_json_round_trip():
    job_ = Job(name="x", payload={"a": [1, 2]}, idempotency_key="k")
    assert Job.from_json(job_.to_json()) == job_


def test_periodic_job_enqueued_once_per_interval_across_workers(q):
    periodic = [PeriodicJob("test.ok", 60)]
    w1 = Worker(q, periodic_jobs=periodic)
    w2 = Worker(q, periodic_jobs=periodic)
    w1.tick_scheduler()
    w2.tick_scheduler()
    w1.tick_scheduler()
    assert q.stats()["pending"] == 1


def test_graceful_shutdown_finishes_running_job(q):
    q.enqueue("test.slow", {"seconds": 0.5})
    w = _worker(q, concurrency=1, poll_timeout=0.1)
    w.start()
    deadline = time.time() + 5
    while q.stats()["pending"] and time.time() < deadline:
        time.sleep(0.02)
    time.sleep(0.05)  # job is running now
    w.stop(timeout=5)
    assert CALLS == [("slow", 0.5)]
    assert q.stats()["consumers"] == 0
    assert q.redis.llen(q.processing_key(w.consumer_ids[0])) == 0


def test_threaded_worker_processes_many_jobs_exactly_once(q):
    for i in range(50):
        q.enqueue("test.ok", {"value": i})
    w = _worker(q, concurrency=4, poll_timeout=0.1)
    w.start()
    deadline = time.time() + 10
    while len(CALLS) < 50 and time.time() < deadline:
        time.sleep(0.02)
    w.stop(timeout=5)
    assert sorted(v for _, v in CALLS) == list(range(50))


def test_run_forever_stops_on_sigterm(q):
    import os
    import signal

    w = _worker(q, poll_timeout=0.1)
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers need the main thread")
    previous = signal.getsignal(signal.SIGTERM)
    try:
        threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        started = time.time()
        w.run_forever(shutdown_timeout=2)
        assert time.time() - started < 5
    finally:
        signal.signal(signal.SIGTERM, previous)
        signal.signal(signal.SIGINT, signal.default_int_handler)
