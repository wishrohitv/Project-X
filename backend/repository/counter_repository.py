"""
SQL side of the denormalized counters.

The definitions below (TRUE_POST_COUNTS / TRUE_PROFILE_COUNTS) are the single
source of truth for what each counter means. The delta events emitted by the
write paths must agree with them; reconciliation repairs any drift.
"""

from __future__ import annotations

from database import SessionLocal
from models import CounterFlushBatch, Posts, Profile
from sqlalchemy import bindparam, func, text, update
from sqlalchemy.dialects.postgresql import insert

POST_FIELDS = (
    "like_count",
    "dislike_count",
    "repost_count",
    "bookmark_count",
    "reply_count",
    "quote_count",
)
PROFILE_FIELDS = ("post_count", "follower_count", "following_count")

# Entity name in delta events -> (model, key column, allowed fields)
ENTITIES = {
    "post": (Posts, Posts.id, POST_FIELDS),
    "user": (Profile, Profile.user_id, PROFILE_FIELDS),
}

TRUE_POST_COUNTS = """
    SELECT p.id AS id,
        (SELECT count(*) FROM likes l
          WHERE l.post_id = p.id AND l.reaction = 'like') AS like_count,
        (SELECT count(*) FROM likes l
          WHERE l.post_id = p.id AND l.reaction = 'dislike') AS dislike_count,
        (SELECT count(*) FROM reposts r WHERE r.post_id = p.id) AS repost_count,
        (SELECT count(*) FROM bookmark b WHERE b.post_id = p.id) AS bookmark_count,
        (SELECT count(*) FROM posts c
          WHERE c.parent_post_id = p.id AND c.is_reply
            AND NOT c.is_deleted AND c.visibility) AS reply_count,
        (SELECT count(*) FROM posts c
          WHERE c.parent_post_id = p.id AND NOT c.is_reply
            AND NOT c.is_deleted AND c.visibility) AS quote_count
    FROM posts p
    WHERE p.id > :after_id AND p.id <= :upto_id
"""

TRUE_PROFILE_COUNTS = """
    SELECT pr.user_id AS id,
        (SELECT count(*) FROM posts p
          WHERE p.user_id = pr.user_id AND NOT p.is_deleted
            AND NOT p.is_reply) AS post_count,
        (SELECT count(*) FROM follower f
          WHERE f.user_id = pr.user_id) AS follower_count,
        (SELECT count(*) FROM follower f
          WHERE f.follower_id = pr.user_id) AS following_count
    FROM profile pr
    WHERE pr.user_id > :after_id AND pr.user_id <= :upto_id
"""


def validate_delta(entity: str, field: str) -> bool:
    spec = ENTITIES.get(entity)
    return spec is not None and field in spec[2]


def apply_batch(batch_id: str, deltas: dict[tuple[str, int], dict[str, int]]) -> bool:
    """
    Apply summed deltas in one transaction, guarded by the batch ledger.
    Returns False when the batch was already applied (replay after a crash).
    Counters are clamped at 0; reconciliation repairs whatever caused a dip.
    """
    session = SessionLocal()
    try:
        inserted = session.execute(
            insert(CounterFlushBatch)
            .values(batch_id=batch_id)
            .on_conflict_do_nothing(index_elements=["batch_id"])
            .returning(CounterFlushBatch.batch_id)
        ).first()
        if inserted is None:
            session.rollback()
            return False
        # Sorted, so concurrent flushers lock rows in the same order (no deadlock)
        for entity, entity_id in sorted(deltas):
            model, key, allowed = ENTITIES[entity]
            values = {
                f: func.greatest(getattr(model, f) + d, 0)
                for f, d in deltas[(entity, entity_id)].items()
                if d and f in allowed
            }
            if not values:
                continue
            if model is Posts:
                # Keep the edit timestamp: a like isn't an edit
                values["updated_at"] = Posts.updated_at
            session.execute(update(model).where(key == entity_id).values(**values))
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _id_bounds(session, table_sql: str, column: str) -> tuple[int, int]:
    row = session.execute(
        text(
            f"SELECT coalesce(min({column}), 0), coalesce(max({column}), 0) FROM {table_sql}"
        )
    ).one()
    return int(row[0]), int(row[1])


def find_drift(entity: str, after_id: int, upto_id: int) -> list[dict]:
    """Rows in (after_id, upto_id] whose stored counters differ from the truth."""
    if entity == "post":
        truth_sql, table, key, fields = TRUE_POST_COUNTS, "posts", "id", POST_FIELDS
    else:
        truth_sql, table, key, fields = (
            TRUE_PROFILE_COUNTS,
            "profile",
            "user_id",
            PROFILE_FIELDS,
        )
    stored = ", ".join(f"s.{f}" for f in fields)
    computed = ", ".join(f"t.{f}" for f in fields)
    sql = f"""
        WITH t AS ({truth_sql})
        SELECT t.* FROM t JOIN {table} s ON s.{key} = t.id
        WHERE ({stored}) IS DISTINCT FROM ({computed})
        ORDER BY t.id
    """
    session = SessionLocal()
    try:
        rows = session.execute(
            text(sql), {"after_id": after_id, "upto_id": upto_id}
        ).mappings()
        return [dict(r) for r in rows]
    finally:
        session.close()


def write_truth(entity: str, rows: list[dict]) -> int:
    """
    Recompute and store the true counts for the given rows' ids. Counts are
    recomputed inside the UPDATE, so a row changing since find_drift is still
    written with its current truth.
    """
    if not rows:
        return 0
    ids = [r["id"] for r in rows]
    if entity == "post":
        truth_sql, table, key, fields = TRUE_POST_COUNTS, "posts", "id", POST_FIELDS
    else:
        truth_sql, table, key, fields = (
            TRUE_PROFILE_COUNTS,
            "profile",
            "user_id",
            PROFILE_FIELDS,
        )
    assignments = ", ".join(f"{f} = t.{f}" for f in fields)
    sql = f"""
        WITH t AS ({truth_sql} AND {"p.id" if entity == "post" else "pr.user_id"} IN :ids)
        UPDATE {table} s SET {assignments}
        FROM t WHERE s.{key} = t.id
    """
    session = SessionLocal()
    try:
        result = session.execute(
            text(sql).bindparams(bindparam("ids", expanding=True)),
            {"after_id": min(ids) - 1, "upto_id": max(ids), "ids": ids},
        )
        session.commit()
        return result.rowcount or 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def id_range(entity: str) -> tuple[int, int]:
    session = SessionLocal()
    try:
        if entity == "post":
            return _id_bounds(session, "posts", "id")
        return _id_bounds(session, "profile", "user_id")
    finally:
        session.close()


def delete_old_batches(older_than_days: int = 7) -> int:
    session = SessionLocal()
    try:
        result = session.execute(
            text(
                "DELETE FROM counter_flush_batches "
                "WHERE applied_at < now() - make_interval(days => :days)"
            ),
            {"days": older_than_days},
        )
        session.commit()
        return result.rowcount or 0
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
