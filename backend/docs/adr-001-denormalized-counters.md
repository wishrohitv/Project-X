# ADR-001: Denormalized counters, like/dislike reactions, Redis job queue

Status: accepted. Migration: `alembic/versions/c4f1a9d2e7b3_denormalized_counters_and_reactions.py`.

## Context

Every post read ran six correlated `COUNT(*)` subqueries per row (likes,
reposts, bookmarks, replies, quotes), and every profile read ran three more
(posts, followers, followings). `posts.parent_post_id` had no index, so the
reply and quote counts scanned the posts table once per row of every feed
page. Background work ran on an in-memory `queue.Queue`: jobs were lost on
restart, each gunicorn worker had its own queue, and failures were dropped
silently.

## Decision 1: where the user counters live

`post_count`, `follower_count` and `following_count` live on **`profile`**.

| | `users` | `profile` (chosen) |
|---|---|---|
| Profile card (`_get_user_profile`) | already joins `profile` for bio/avatar | no extra join |
| Lists (followers, search, trending people) | already outer-join `profile` for avatars | no extra join |
| Auth (`get_user_role`, on every authenticated request), login, refresh | read `users` | unaffected |
| Write contention | follow bursts would update the row every request reads; `users` also takes password/verification writes | counter writes stay off the auth row |

No query that reads only `users` needs these counters, so the guidance "keep
them on `users` if auth/header/list queries read `users` without joining
`profiles`" doesn't apply. The migration creates a `profile` row for any user
missing one (signup always created one), and reads use `COALESCE(..., 0)`.

## Decision 2: counter definitions

Single source of truth: `repository/counter_repository.py` (`TRUE_POST_COUNTS`,
`TRUE_PROFILE_COUNTS`). The migration backfill, the write-path deltas and the
reconciliation job all use these definitions, and `tests/test_migration.py`
asserts they agree.

| Column | Counts |
|---|---|
| `posts.like_count` / `dislike_count` | `likes` rows with that `reaction` |
| `posts.repost_count` / `bookmark_count` | rows in `reposts` / `bookmark` |
| `posts.reply_count` (API: `replies_count`) | public, non-deleted replies (same set as `GET /posts/<id>/replies`) |
| `posts.quote_count` | public, non-deleted quotes (same set as "quoted by") |
| `profile.post_count` | the user's non-deleted, non-reply posts |
| `profile.follower_count` / `following_count` | `follower` rows |

Two changes from the old aggregates: `replies_count` no longer counts deleted
or private replies, and `post_count` no longer counts deleted posts or
replies. Both now match the lists the client shows.

## Decision 3: dislikes extend the `likes` table

`likes.reaction` is an enum (`like` | `dislike`, server default `like`) with
`UNIQUE (user_id, post_id)`. Existing rows become likes, duplicate rows (which
the old check-then-insert code allowed) are collapsed to the oldest one, and
`updated_at` records switches.

Write semantics (`post_repository._set_reaction`):

- `POST /posts/<id>/like|dislike` sets that reaction, switching from the other. Idempotent.
- `DELETE /posts/<id>/like|dislike` removes that reaction only. Idempotent.
- The previous state comes from the statement that changed the row
  (`INSERT ... ON CONFLICT DO NOTHING RETURNING`, then `SELECT ... FOR UPDATE`,
  or `DELETE ... RETURNING`). Concurrent identical requests therefore produce
  one transition and one delta. A switch emits `-1` on one counter and `+1` on
  the other in a single event.

`follower`, `bookmark` and `reposts` get the same `UNIQUE` treatment so their
writes can detect real state changes too. Bookmark and repost POST/DELETE are
now set/unset instead of both toggling.

## Decision 4: queue, outbox and counter pipeline

```
request txn ──► domain write + outbox row(s)  ──commit──► fast-path publish ─┐
                                                 relay (every 5 s) ─────────┤
                                                                            ▼
                         Redis queue (LIST pending / per-consumer processing / ZSET delayed / LIST dead)
                                                                            │
          counters.delta ─► Lua: exactly-once per event_id, HINCRBY pending hash, SADD dirty
          notifications.* ─► INSERT ... ON CONFLICT (dedupe_key) DO NOTHING, push socket event
                                                                            │
          counters.flush (every 2 s) ─► Lua drain into in-flight batch ─► one SQL txn:
                                        ledger insert + one UPDATE per entity (summed delta)
          counters.reconcile (hourly) ─► recompute in id chunks, rewrite drifted, quiet rows
```

- **Transactional outbox** (`outbox_events`): jobs are staged in the same
  transaction as the write. A crash or Redis outage after commit can't lose
  them; the relay publishes leftovers. Each row is enqueued with idempotency
  key `outbox:<id>`, so the fast path and the relay racing each other produce
  one job.
- **Reliable queue** (`tasks/queue.py`): `BLMOVE` into a per-consumer
  processing list; ack removes it. Consumers heartbeat from a separate thread;
  the reaper requeues jobs of consumers silent for 60 s and counts that as an
  attempt, so a job that crashes its worker ends up dead rather than looping.
  Retries use exponential backoff with jitter (2 s to 5 min), bounded by
  `max_attempts` (default 5). `PermanentJobError` and unknown job names go
  straight to the dead list. `RedisQueue.retry_dead()` replays dead jobs.
  Completed job ids get a done marker, so a job redelivered after it
  succeeded is skipped.
- **Graceful shutdown** (`tasks/worker.py`): SIGTERM/SIGINT stop new
  reservations; running jobs finish within `--shutdown-timeout`. Anything cut
  off stays in its processing list and is redelivered.
- **Periodic jobs** use one `SET NX EX <interval>` slot per job, so a fleet of
  workers enqueues each tick once.

### Why deltas instead of `COUNT(*)` per event

Recounting on every event costs O(rows for that entity) per write. A viral
post would recount a growing number of likes on every new like, and every
write would lock the same `posts` row. Here an event is one `HINCRBY`; the
flush sums every event for an entity in the interval and writes one `UPDATE`.
A thousand likes on one post in 2 s become one row update. Net-zero bursts
(like, unlike) write nothing.

Exactly-once handling: the event id guard in Lua makes buffering idempotent
under redelivery. The `counter_flush_batches` ledger row is inserted in the
same transaction as the counter UPDATEs, so replaying a drained batch after a
crash is a no-op. Counters clamp at 0.

### Reconciliation

`counters.reconcile` recomputes the true counts in chunks of 1,000 ids and
rewrites rows that differ. It skips entities with pending, in-flight or
recent (10 min) activity, whose unapplied deltas would otherwise be counted
twice, and picks them up on a later pass once quiet. Run it on demand with
`python -c "from services import counter_service; print(counter_service.reconcile())"`.

Residual risk: if an event waits in the queue for more than 10 minutes and
reconciliation touches that entity meanwhile, the entity is off by that
event until the next pass corrects it.

## Consistency you get

- Counts are eventually consistent: normally within one flush interval (2 s)
  plus queue latency. A flush invalidates the cached detail, replies and
  interacted-user lists of the posts it touched; cached feeds and profile
  post lists refresh at most every 10 s.
- The viewer's own state (`reaction`, `is_liked`, `is_disliked`,
  `is_bookmarked`, `is_reposted`) is read from the source tables and is fresh
  right after the write.
- Reaction endpoints return the viewer's state, not counts, because the
  counts don't include the event yet at response time.

## Caching change

Cache invalidation used `SCAN` plus `DELETE` across the whole Redis keyspace
on every like, bookmark and follow. It is now versioned keys (`utils/cache.py`):
readers embed scope versions in the key, writers `INCR` the version, which is
O(1). Scopes: `feed`, `post:<id>`, `viewer:<id>`, `user:<id>`, `notifications:<id>`.

## Operations

- Apply: `alembic upgrade head`. The unique constraints and indexes build in
  the migration transaction and block writes to those tables while they
  build. On a large database, pre-create them with `CREATE [UNIQUE] INDEX
  CONCURRENTLY` under the same names; the migration reuses them.
- Downgrade deletes dislike rows (the old schema can't represent them).
- Worker: `python -m tasks.worker --concurrency 4`, with
  `WORKER_IN_PROCESS=false` on the web processes. With an out-of-process
  worker, Socket.IO events go through the Redis message queue automatically
  (`SOCKETIO_MESSAGE_QUEUE` overrides it; `none` disables it).
- Cluster: every multi-key Lua script keeps its keys under one hash tag
  (`{counters}`, `{<queue name>}`).
