"""Counter buffer, flush, crash recovery and reconciliation."""

import uuid

from repository import counter_repository
from services import counter_service

from tests.conftest import sql_row, sql_scalar


def _event(*deltas):
    return uuid.uuid4().hex, [list(d) for d in deltas]


def test_record_deltas_is_exactly_once_per_event(redis_client):
    event_id, deltas = _event(("post", 7, "like_count", 1))
    assert counter_service.record_deltas(event_id, deltas) is True
    assert counter_service.record_deltas(event_id, deltas) is False  # redelivery
    assert counter_service.pending_delta("post", 7) == {"like_count": 1}


def test_deltas_coalesce_per_entity(redis_client):
    for _ in range(100):
        counter_service.record_deltas(*_event(("post", 1, "like_count", 1)))
    for _ in range(30):
        counter_service.record_deltas(*_event(("post", 1, "like_count", -1)))
    counter_service.record_deltas(
        *_event(("post", 1, "like_count", -1), ("post", 1, "dislike_count", 1))
    )
    assert counter_service.pending_delta("post", 1) == {
        "like_count": 69,
        "dislike_count": 1,
    }

    batch_id = counter_service.drain()
    assert counter_service.read_batch(batch_id) == {
        ("post", 1): {"like_count": 69, "dislike_count": 1}
    }
    # Drained atomically: nothing left pending or dirty
    assert counter_service.pending_delta("post", 1) == {}
    assert not redis_client.smembers(counter_service.K_DIRTY)


def test_net_zero_delta_produces_no_batch(redis_client):
    counter_service.record_deltas(*_event(("post", 3, "like_count", 1)))
    counter_service.record_deltas(*_event(("post", 3, "like_count", -1)))
    assert counter_service.drain() is None


def test_flush_applies_one_update_per_entity(make_user, make_post):
    user = make_user()
    post_id = make_post(user)
    for _ in range(25):
        counter_service.record_deltas(*_event(("post", post_id, "like_count", 1)))
    counter_service.record_deltas(*_event(("user", user.id, "follower_count", 2)))

    stats = counter_service.flush()
    assert stats["batches"] == 1 and stats["entities"] == 2
    assert sql_scalar("SELECT like_count FROM posts WHERE id = :i", i=post_id) == 25
    assert (
        sql_scalar("SELECT follower_count FROM profile WHERE user_id = :u", u=user.id)
        == 2
    )
    assert sql_scalar("SELECT count(*) FROM counter_flush_batches") == 1


def test_counter_flush_does_not_touch_post_updated_at(make_user, make_post):
    post_id = make_post(make_user())
    before = sql_scalar("SELECT updated_at FROM posts WHERE id = :i", i=post_id)
    counter_service.record_deltas(*_event(("post", post_id, "like_count", 1)))
    counter_service.flush()
    assert sql_scalar("SELECT updated_at FROM posts WHERE id = :i", i=post_id) == before


def test_counters_never_go_negative(make_user, make_post):
    post_id = make_post(make_user())
    counter_service.record_deltas(*_event(("post", post_id, "like_count", -5)))
    counter_service.flush()
    assert sql_scalar("SELECT like_count FROM posts WHERE id = :i", i=post_id) == 0


def test_crash_after_drain_is_recovered_by_next_flush(
    make_user, make_post, redis_client
):
    post_id = make_post(make_user())
    counter_service.record_deltas(*_event(("post", post_id, "repost_count", 3)))
    batch_id = counter_service.drain()  # worker dies here, before applying
    # Age the batch past the stale threshold
    redis_client.zadd(counter_service.K_INFLIGHT_INDEX, {batch_id: 0})

    stats = counter_service.flush()
    assert stats["recovered"] == 1
    assert sql_scalar("SELECT repost_count FROM posts WHERE id = :i", i=post_id) == 3


def test_crash_after_sql_commit_does_not_double_count(
    make_user, make_post, redis_client
):
    """Applied in SQL, then died before deleting the in-flight batch."""
    post_id = make_post(make_user())
    counter_service.record_deltas(*_event(("post", post_id, "bookmark_count", 4)))
    batch_id = counter_service.drain()
    deltas = counter_service.read_batch(batch_id)
    assert counter_repository.apply_batch(batch_id, deltas) is True
    redis_client.zadd(counter_service.K_INFLIGHT_INDEX, {batch_id: 0})

    counter_service.flush()  # replays the batch; the ledger makes it a no-op
    assert sql_scalar("SELECT bookmark_count FROM posts WHERE id = :i", i=post_id) == 4
    assert not redis_client.zrange(counter_service.K_INFLIGHT_INDEX, 0, -1)


def test_apply_batch_ignores_unknown_fields(make_user, make_post):
    post_id = make_post(make_user())
    assert counter_repository.apply_batch(
        "b1", {("post", post_id): {"like_count": 1, "user_id": 99}}
    )
    row = sql_row("SELECT like_count, user_id FROM posts WHERE id = :i", i=post_id)
    assert row["like_count"] == 1 and row["user_id"] != 99


def test_reconcile_repairs_drift(make_user, make_post):
    author, fan = make_user(), make_user()
    post_id = make_post(author)
    from database import engine
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO likes (post_id, user_id, reaction, created_at) "
                "VALUES (:p, :u, 'like', now())"
            ),
            {"p": post_id, "u": fan.id},
        )
        conn.execute(
            text(
                'INSERT INTO follower (user_id, follower_id, "timestamp") '
                "VALUES (:a, :f, now())"
            ),
            {"a": author.id, "f": fan.id},
        )
        conn.execute(
            text("UPDATE posts SET dislike_count = 9, quote_count = 2 WHERE id = :p"),
            {"p": post_id},
        )

    stats = counter_service.reconcile()
    assert stats["fixed"] >= 3  # post, author profile, fan profile
    row = sql_row(
        "SELECT like_count, dislike_count, quote_count FROM posts WHERE id = :p",
        p=post_id,
    )
    assert dict(row) == {"like_count": 1, "dislike_count": 0, "quote_count": 0}
    assert sql_row(
        "SELECT post_count, follower_count FROM profile WHERE user_id = :u", u=author.id
    ) == {"post_count": 1, "follower_count": 1}
    assert (
        sql_scalar("SELECT following_count FROM profile WHERE user_id = :u", u=fan.id)
        == 1
    )
    # Second pass finds nothing
    assert counter_service.reconcile()["drifted"] == 0


def test_reconcile_skips_entities_with_pending_activity(make_user, make_post):
    post_id = make_post(make_user())
    from database import engine
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(
            text("UPDATE posts SET like_count = 5 WHERE id = :p"), {"p": post_id}
        )
    counter_service.record_deltas(*_event(("post", post_id, "like_count", 1)))

    stats = counter_service.reconcile()
    assert stats["skipped_busy"] >= 1
    assert sql_scalar("SELECT like_count FROM posts WHERE id = :p", p=post_id) == 5

    # Without the activity guard it is repaired immediately
    counter_service.reconcile(respect_activity=False)
    assert sql_scalar("SELECT like_count FROM posts WHERE id = :p", p=post_id) == 0


def test_reconcile_is_single_flight(redis_client):
    redis_client.set(counter_service.K_RECONCILE_LOCK, "1")
    assert counter_service.reconcile() == {"drifted": 0, "fixed": 0, "skipped_busy": 0}


def test_reconcile_walks_id_ranges_in_chunks(make_user, make_post):
    user = make_user()
    ids = [make_post(user) for _ in range(7)]
    from database import engine
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE posts SET repost_count = 1"))
    stats = counter_service.reconcile(entities=("post",), chunk=2)
    assert stats["fixed"] == len(ids)
    assert sql_scalar("SELECT sum(repost_count) FROM posts") == 0
