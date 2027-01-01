"""
Coalesced counter updates.

Write path (per event, O(1)):
    request transaction  -> stages a "counters.delta" outbox row with an event id
    counters.delta job   -> record_deltas(): one Lua call that, exactly once per
                            event id, HINCRBYs the entity's pending hash and
                            marks it dirty

Flush (periodic "counters.flush" job, every Settings.COUNTER_FLUSH_INTERVAL s):
    drain()    -> atomically moves the pending hashes of up to N dirty entities
                  into one in-flight batch hash
    apply      -> one SQL transaction: ledger insert + one UPDATE per entity
                  with the summed delta (1,000 likes on a hot post in one
                  interval become one UPDATE)
    complete   -> delete the in-flight batch
A crash between drain and complete leaves the batch in the in-flight index;
the next flush replays it and the SQL ledger turns a replay of an applied
batch into a no-op.

Reconciliation (periodic "counters.reconcile" job): recomputes true counts in
id-range chunks and rewrites drifted rows, skipping entities with recent or
pending activity, whose in-flight deltas would otherwise be double counted.

All keys share the `{counters}` hash tag, so multi-key Lua stays on one slot.
"""

from __future__ import annotations

import logging
import time
import uuid

from database import redis_client
from repository import counter_repository
from utils import cache

Log = logging.getLogger(__name__)

K_PENDING = "{counters}:pending:"  # + member -> HASH field -> delta
K_DIRTY = "{counters}:dirty"  # SET of members with pending deltas
K_SEEN = "{counters}:seen:"  # + event_id, exactly-once guard
K_RECENT = "{counters}:recent:"  # + member, reconciliation backs off while set
K_INFLIGHT = "{counters}:inflight:"  # + batch_id -> HASH "member|field" -> delta
K_INFLIGHT_INDEX = "{counters}:inflight"  # ZSET batch_id -> drained at
K_RECONCILE_LOCK = "{counters}:reconcile-lock"

SEEN_TTL = 7 * 24 * 60 * 60  # longer than any plausible redelivery delay
RECENT_TTL = 10 * 60
STALE_INFLIGHT_SECONDS = 60
DRAIN_BATCH_SIZE = 500
RECONCILE_CHUNK = 1000
FEED_REFRESH_SECONDS = 10  # max staleness of counters inside cached feeds

# KEYS: [seen, dirty, pending_1, recent_1, pending_2, recent_2, ...]
# ARGV: [seen_ttl, recent_ttl, member_1, field_1, delta_1, member_2, ...]
_RECORD = """
if not redis.call('SET', KEYS[1], '1', 'NX', 'EX', tonumber(ARGV[1])) then
    return 0
end
local n = (#ARGV - 2) / 3
for i = 0, n - 1 do
    local member = ARGV[3 + i * 3]
    local field = ARGV[4 + i * 3]
    local delta = tonumber(ARGV[5 + i * 3])
    redis.call('HINCRBY', KEYS[3 + i * 2], field, delta)
    redis.call('SADD', KEYS[2], member)
    redis.call('SET', KEYS[4 + i * 2], '1', 'EX', tonumber(ARGV[2]))
end
return 1
"""

# KEYS: [dirty, inflight, inflight_index, pending_1, pending_2, ...]
# ARGV: [batch_id, now, member_1, member_2, ...]
_DRAIN = """
for i = 4, #KEYS do
    local member = ARGV[i - 1]
    local h = redis.call('HGETALL', KEYS[i])
    for j = 1, #h, 2 do
        local d = tonumber(h[j + 1])
        if d ~= 0 then
            redis.call('HINCRBY', KEYS[2], member .. '|' .. h[j], d)
        end
    end
    redis.call('DEL', KEYS[i])
    redis.call('SREM', KEYS[1], member)
end
local size = redis.call('HLEN', KEYS[2])
if size > 0 then
    redis.call('ZADD', KEYS[3], tonumber(ARGV[2]), ARGV[1])
end
return size
"""

_scripts: dict[int, tuple] = {}


def _r():
    return redis_client


def _script(name: str):
    # Cache per client object so tests that swap the client get fresh scripts
    client = _r()
    cached = _scripts.get(id(client))
    if cached is None or cached[0] is not client:
        cached = (
            client,
            client.register_script(_RECORD),
            client.register_script(_DRAIN),
        )
        _scripts[id(client)] = cached
    return cached[1] if name == "record" else cached[2]


def member(entity: str, entity_id: int) -> str:
    return f"{entity}:{int(entity_id)}"


def parse_member(value: str) -> tuple[str, int]:
    entity, _, raw_id = value.partition(":")
    return entity, int(raw_id)


# Producer side ----------------------------------------------------------
def stage_deltas(session, deltas: list[tuple[str, int, str, int]]):
    """
    Stage a counters.delta outbox row in the caller's transaction.
    `deltas` items are (entity, id, field, delta); zero deltas are dropped.
    Returns the StagedEvent, or None when there is nothing to count.
    """
    from tasks import outbox

    items = [
        [entity, int(entity_id), field, int(delta)]
        for entity, entity_id, field, delta in deltas
        if delta and entity_id is not None
    ]
    if not items:
        return None
    for entity, _, field, _ in items:
        if not counter_repository.validate_delta(entity, field):
            raise ValueError(f"Unknown counter {entity}.{field}")
    return outbox.stage(
        session,
        "counters.delta",
        {"event_id": uuid.uuid4().hex, "deltas": items},
    )


def mark_recent_from_payload(payload: dict) -> None:
    """Flag entities as busy as soon as their event is published."""
    members = {member(d[0], d[1]) for d in payload.get("deltas", [])}
    if not members:
        return
    pipe = _r().pipeline(transaction=False)
    for m in members:
        pipe.set(f"{K_RECENT}{m}", "1", ex=RECENT_TTL)
    pipe.execute()


# Consumer side ----------------------------------------------------------
def record_deltas(event_id: str, deltas: list[list]) -> bool:
    """Buffer one event's deltas exactly once. False if already recorded."""
    keys = [f"{K_SEEN}{event_id}", K_DIRTY]
    args: list = [SEEN_TTL, RECENT_TTL]
    for entity, entity_id, field, delta in deltas:
        m = member(entity, entity_id)
        keys += [f"{K_PENDING}{m}", f"{K_RECENT}{m}"]
        args += [m, field, int(delta)]
    return bool(_script("record")(keys=keys, args=args))


def drain(max_members: int = DRAIN_BATCH_SIZE) -> str | None:
    """Move pending deltas of up to `max_members` dirty entities into a new batch."""
    members = _r().srandmember(K_DIRTY, max_members)
    if not members:
        return None
    batch_id = uuid.uuid4().hex
    size = _script("drain")(
        keys=[K_DIRTY, f"{K_INFLIGHT}{batch_id}", K_INFLIGHT_INDEX]
        + [f"{K_PENDING}{m}" for m in members],
        args=[batch_id, time.time(), *members],
    )
    return batch_id if size else None


def read_batch(batch_id: str) -> dict[tuple[str, int], dict[str, int]]:
    raw = _r().hgetall(f"{K_INFLIGHT}{batch_id}")
    deltas: dict[tuple[str, int], dict[str, int]] = {}
    for key, value in raw.items():
        m, _, field = key.rpartition("|")
        entity, entity_id = parse_member(m)
        if not counter_repository.validate_delta(entity, field):
            Log.error(f"Dropping unknown counter {entity}.{field} in batch {batch_id}")
            continue
        deltas.setdefault((entity, entity_id), {})[field] = int(value)
    return deltas


def _apply(batch_id: str) -> int:
    deltas = read_batch(batch_id)
    applied = counter_repository.apply_batch(batch_id, deltas) if deltas else False
    pipe = _r().pipeline(transaction=True)
    pipe.delete(f"{K_INFLIGHT}{batch_id}")
    pipe.zrem(K_INFLIGHT_INDEX, batch_id)
    pipe.execute()
    if applied:
        # Cached post details and profile lists show these counters
        cache.bump(
            *(f"post:{i}" for e, i in deltas if e == "post"),
            *(f"user:{i}" for e, i in deltas if e == "user"),
        )
        if any(e == "post" for e, _ in deltas):
            # Feeds embed counters too; refresh them at most every few seconds
            cache.bump_throttled("feed", FEED_REFRESH_SECONDS)
    return len(deltas) if applied else 0


def flush(max_batches: int = 20) -> dict[str, int]:
    """Replay stale in-flight batches, then drain and apply new ones."""
    stats = {"recovered": 0, "batches": 0, "entities": 0}
    stale = _r().zrangebyscore(
        K_INFLIGHT_INDEX, "-inf", time.time() - STALE_INFLIGHT_SECONDS
    )
    for batch_id in stale:
        stats["entities"] += _apply(batch_id)
        stats["recovered"] += 1
    for _ in range(max_batches):
        batch_id = drain()
        if batch_id is None:
            break
        stats["entities"] += _apply(batch_id)
        stats["batches"] += 1
    return stats


def pending_delta(entity: str, entity_id: int) -> dict[str, int]:
    """Deltas recorded but not yet flushed (for diagnostics/tests)."""
    raw = _r().hgetall(f"{K_PENDING}{member(entity, entity_id)}")
    return {k: int(v) for k, v in raw.items()}


def _busy(members: list[str]) -> set[str]:
    if not members:
        return set()
    pipe = _r().pipeline(transaction=False)
    for m in members:
        pipe.exists(f"{K_RECENT}{m}", f"{K_PENDING}{m}")
        pipe.sismember(K_DIRTY, m)
    results = pipe.execute()
    busy = set()
    for i, m in enumerate(members):
        if results[2 * i] or results[2 * i + 1]:
            busy.add(m)
    # Entities inside an unapplied batch are busy too
    for batch_id in _r().zrange(K_INFLIGHT_INDEX, 0, -1):
        for key in _r().hkeys(f"{K_INFLIGHT}{batch_id}"):
            busy.add(key.rpartition("|")[0])
    return busy


def reconcile(
    entities: tuple[str, ...] = ("post", "user"),
    chunk: int = RECONCILE_CHUNK,
    respect_activity: bool = True,
) -> dict[str, int]:
    """
    Full-table drift repair. Chunked by id so each statement stays short.
    With respect_activity, entities with recent or pending deltas are left
    for a later pass.
    """
    stats = {"drifted": 0, "fixed": 0, "skipped_busy": 0}
    if not _r().set(K_RECONCILE_LOCK, "1", nx=True, ex=30 * 60):
        Log.info("Counter reconciliation already running elsewhere")
        return stats
    try:
        for entity in entities:
            low, high = counter_repository.id_range(entity)
            after = low - 1
            while after < high:
                upto = after + chunk
                drifted = counter_repository.find_drift(entity, after, upto)
                if drifted:
                    stats["drifted"] += len(drifted)
                    if respect_activity:
                        busy = _busy([member(entity, r["id"]) for r in drifted])
                        quiet = [
                            r for r in drifted if member(entity, r["id"]) not in busy
                        ]
                        stats["skipped_busy"] += len(drifted) - len(quiet)
                    else:
                        quiet = drifted
                    stats["fixed"] += counter_repository.write_truth(entity, quiet)
                    cache.bump(*(f"{entity}:{r['id']}" for r in quiet))
                after = upto
    finally:
        _r().delete(K_RECONCILE_LOCK)
    if stats["drifted"]:
        Log.warning(f"Counter reconciliation: {stats}")
    return stats
