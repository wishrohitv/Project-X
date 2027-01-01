"""
Redis-backed reliable job queue.

Layout (all keys share the `{<queue>}` hash tag, so they live on one cluster
slot and the Lua scripts stay cluster-safe):

    rq:{q}:pending            LIST  jobs ready to run (LPUSH in, consumed from the right)
    rq:{q}:processing:<wid>   LIST  jobs reserved by one consumer (reliable-queue pattern)
    rq:{q}:delayed            ZSET  jobs waiting for a retry, scored by due time
    rq:{q}:dead               LIST  jobs that exhausted retries or failed permanently
    rq:{q}:consumers          ZSET  consumer id -> last heartbeat
    rq:{q}:idem:<key>         STR   enqueue-time idempotency key (dedupes duplicate enqueues)
    rq:{q}:done:<job_id>      STR   completion marker (skips a job redelivered after it succeeded)

Delivery is at-least-once. A job is reserved with BLMOVE into the consumer's
processing list and only removed after it succeeded or was rescheduled, so a
crash leaves it in the processing list, where the reaper returns it to
pending once the consumer's heartbeat goes stale. Handlers must therefore be
idempotent; the done marker and per-handler keys (counter event ids,
notification dedupe keys) provide that.
"""

from __future__ import annotations

import json
import logging
import random
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

Log = logging.getLogger(__name__)

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_IDEMPOTENCY_TTL = 24 * 60 * 60  # seconds
DONE_MARKER_TTL = 60 * 60  # seconds
BACKOFF_BASE = 2.0  # seconds
BACKOFF_CAP = 300.0  # seconds


class PermanentJobError(Exception):
    """Raised by a handler when retrying can't help (bad payload, missing row)."""


@dataclass
class Job:
    name: str
    payload: dict[str, Any]
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    attempts: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    idempotency_key: str | None = None
    enqueued_at: float = field(default_factory=time.time)
    last_error: str | None = None
    failed_at: float | None = None

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, raw: str) -> "Job":
        data = json.loads(raw)
        return cls(**data)


def backoff_seconds(attempts: int) -> float:
    """Exponential backoff with jitter: ~2s, 4s, 8s ... capped at 5 minutes."""
    delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** max(attempts - 1, 0)))
    return delay * random.uniform(0.5, 1.0)


# Moves due jobs from the delayed set to pending atomically, so two schedulers
# can't both promote the same job.
_PROMOTE_DUE = """
local items = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, tonumber(ARGV[2]))
for _, raw in ipairs(items) do
    redis.call('ZREM', KEYS[1], raw)
    redis.call('LPUSH', KEYS[2], raw)
end
return #items
"""


class RedisQueue:
    def __init__(self, redis, name: str = "default", prefix: str = "rq"):
        self.redis = redis
        self.name = name
        base = f"{prefix}:{{{name}}}"
        self.k_pending = f"{base}:pending"
        self.k_delayed = f"{base}:delayed"
        self.k_dead = f"{base}:dead"
        self.k_consumers = f"{base}:consumers"
        self._k_processing = f"{base}:processing:"
        self._k_idem = f"{base}:idem:"
        self._k_done = f"{base}:done:"
        self._promote = redis.register_script(_PROMOTE_DUE)

    # Keys -------------------------------------------------------------
    def processing_key(self, consumer_id: str) -> str:
        return f"{self._k_processing}{consumer_id}"

    def idempotency_key(self, key: str) -> str:
        return f"{self._k_idem}{key}"

    def done_key(self, job_id: str) -> str:
        return f"{self._k_done}{job_id}"

    # Producer ---------------------------------------------------------
    def enqueue(
        self,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
        idempotency_ttl: int = DEFAULT_IDEMPOTENCY_TTL,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        delay: float = 0,
    ) -> str | None:
        """
        Enqueue a job. Returns its id, or None when `idempotency_key` was
        already used within `idempotency_ttl` seconds (duplicate enqueue).
        """
        job = Job(
            name=name,
            payload=payload or {},
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )
        if idempotency_key is not None:
            claimed = self.redis.set(
                self.idempotency_key(idempotency_key),
                job.id,
                nx=True,
                ex=idempotency_ttl,
            )
            if not claimed:
                Log.debug(f"Duplicate enqueue skipped: {idempotency_key}")
                return None
        try:
            if delay > 0:
                self.redis.zadd(self.k_delayed, {job.to_json(): time.time() + delay})
            else:
                self.redis.lpush(self.k_pending, job.to_json())
        except Exception:
            # Release the key so a later retry of this enqueue isn't swallowed
            if idempotency_key is not None:
                try:
                    self.redis.delete(self.idempotency_key(idempotency_key))
                except Exception:
                    pass
            raise
        return job.id

    # Consumer ---------------------------------------------------------
    def reserve(
        self, consumer_id: str, timeout: float | None = 1.0
    ) -> tuple[str, Job] | None:
        """
        Wait up to `timeout` seconds for a job (None: don't wait).
        Returns (raw, job) or None.
        """
        if timeout:
            raw = self.redis.blmove(
                self.k_pending,
                self.processing_key(consumer_id),
                timeout,
                "RIGHT",
                "LEFT",
            )
        else:
            raw = self.redis.lmove(
                self.k_pending, self.processing_key(consumer_id), "RIGHT", "LEFT"
            )
        if raw is None:
            return None
        try:
            return raw, Job.from_json(raw)
        except Exception as e:
            # Unparseable payload: park it in the dead list as-is
            Log.error(f"Dropping malformed job to dead letter: {e}")
            pipe = self.redis.pipeline(transaction=True)
            pipe.lrem(self.processing_key(consumer_id), 1, raw)
            pipe.lpush(self.k_dead, raw)
            pipe.execute()
            return None

    def is_done(self, job: Job) -> bool:
        return bool(self.redis.exists(self.done_key(job.id)))

    def ack(self, consumer_id: str, raw: str, job: Job) -> None:
        pipe = self.redis.pipeline(transaction=True)
        pipe.set(self.done_key(job.id), "1", ex=DONE_MARKER_TTL)
        pipe.lrem(self.processing_key(consumer_id), 1, raw)
        pipe.execute()

    def fail(
        self,
        consumer_id: str,
        raw: str,
        job: Job,
        error: str,
        *,
        permanent: bool = False,
    ) -> str:
        """
        Record a failed attempt. Retries with backoff until max_attempts, then
        moves the job to the dead list. Returns "retry" or "dead".
        """
        job.attempts += 1
        job.last_error = error[:2000]
        pipe = self.redis.pipeline(transaction=True)
        pipe.lrem(self.processing_key(consumer_id), 1, raw)
        if permanent or job.attempts >= job.max_attempts:
            job.failed_at = time.time()
            pipe.lpush(self.k_dead, job.to_json())
            outcome = "dead"
        else:
            pipe.zadd(
                self.k_delayed,
                {job.to_json(): time.time() + backoff_seconds(job.attempts)},
            )
            outcome = "retry"
        pipe.execute()
        return outcome

    # Maintenance ------------------------------------------------------
    def promote_due(self, now: float | None = None, limit: int = 500) -> int:
        """Move delayed jobs whose due time has passed back to pending."""
        return int(
            self._promote(
                keys=[self.k_delayed, self.k_pending],
                args=[now if now is not None else time.time(), limit],
            )
        )

    def heartbeat(self, consumer_ids: list[str]) -> None:
        if not consumer_ids:
            return
        now = time.time()
        self.redis.zadd(self.k_consumers, {cid: now for cid in consumer_ids})

    def unregister(self, consumer_ids: list[str]) -> None:
        if consumer_ids:
            self.redis.zrem(self.k_consumers, *consumer_ids)

    def requeue_orphans(self, stale_after: float = 60.0) -> int:
        """
        Return jobs held by consumers whose heartbeat is older than
        `stale_after` seconds. A redelivery counts as an attempt, so a job that
        keeps crashing its worker ends in the dead list instead of looping.
        """
        cutoff = time.time() - stale_after
        stale = self.redis.zrangebyscore(self.k_consumers, "-inf", cutoff)
        moved = 0
        for consumer_id in stale:
            key = self.processing_key(consumer_id)
            while True:
                raw = self.redis.lindex(key, -1)
                if raw is None:
                    break
                try:
                    job = Job.from_json(raw)
                except Exception:
                    pipe = self.redis.pipeline(transaction=True)
                    pipe.lrem(key, 1, raw)
                    pipe.lpush(self.k_dead, raw)
                    pipe.execute()
                    continue
                self.fail(consumer_id, raw, job, "consumer died while running job")
                moved += 1
            self.redis.zrem(self.k_consumers, consumer_id)
        if moved:
            Log.warning(
                f"Requeued {moved} orphaned job(s) from {len(stale)} consumer(s)"
            )
        return moved

    # Dead letters -----------------------------------------------------
    def dead_jobs(self, limit: int = 100) -> list[Job]:
        jobs = []
        for raw in self.redis.lrange(self.k_dead, 0, limit - 1):
            try:
                jobs.append(Job.from_json(raw))
            except Exception:
                continue
        return jobs

    def retry_dead(self, limit: int = 100) -> int:
        """Move up to `limit` dead jobs back to pending with a fresh attempt budget."""
        moved = 0
        for _ in range(limit):
            raw = self.redis.rpop(self.k_dead)
            if raw is None:
                break
            try:
                job = Job.from_json(raw)
            except Exception:
                Log.error("Discarding malformed dead job")
                continue
            job.attempts = 0
            job.failed_at = None
            self.redis.lpush(self.k_pending, job.to_json())
            moved += 1
        return moved

    def stats(self) -> dict[str, int]:
        pipe = self.redis.pipeline(transaction=False)
        pipe.llen(self.k_pending)
        pipe.zcard(self.k_delayed)
        pipe.llen(self.k_dead)
        pipe.zcard(self.k_consumers)
        pending, delayed, dead, consumers = pipe.execute()
        return {
            "pending": pending,
            "delayed": delayed,
            "dead": dead,
            "consumers": consumers,
        }
