"""
The c4f1a9d2e7b3 migration on legacy data: likes become reactions, duplicate
relationship rows collapse, counters are backfilled to the same values the
reconciliation job computes, and downgrade/upgrade round-trips.

Runs in a scratch database "<TEST_DATABASE_URL db>_migration", created and
dropped by the test.
"""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from tests.conftest import TEST_DATABASE_URL

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set"
)

HEAD = "c4f1a9d2e7b3"
PREVIOUS = "76308f3e4d2c"


@pytest.fixture
def scratch_url():
    base = make_url(TEST_DATABASE_URL)
    name = f"{base.database}_migration"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name)
    yield url
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _alembic(url, monkeypatch):
    from alembic import command
    from alembic.config import Config

    monkeypatch.setenv("ALEMBIC_DB_URL", url.render_as_string(hide_password=False))
    cfg = Config(os.path.join(os.getcwd(), "alembic.ini"))
    return command, cfg


def _seed_legacy(conn):
    def user(uid, with_profile=True):
        conn.execute(
            text(
                "INSERT INTO users (id, name, username, email, provider, created_at, role, "
                "account_status, is_verified) VALUES (:i, 'n', :u, :e, 'local', now(), 3, "
                "'active', true)"
            ),
            {"i": uid, "u": f"u{uid}", "e": f"u{uid}@x.io"},
        )
        if with_profile:
            conn.execute(
                text("INSERT INTO profile (user_id, country) VALUES (:i, 'in')"),
                {"i": uid},
            )

    conn.execute(text("INSERT INTO role (id, role) VALUES (3, 'user')"))
    for uid in (1, 2, 3):
        user(uid)
    user(4, with_profile=False)

    def post(pid, uid, parent=None, reply=False, deleted=False, visible=True):
        conn.execute(
            text(
                "INSERT INTO posts (id, user_id, text, visibility, parent_post_id, is_reply, "
                "age_rating, is_template, is_deleted, created_at, updated_at) VALUES "
                "(:p, :u, 't', :v, :par, :r, 'pg13', false, :d, now(), now())"
            ),
            {"p": pid, "u": uid, "v": visible, "par": parent, "r": reply, "d": deleted},
        )

    post(1, 1)
    post(2, 2, parent=1, reply=True)  # counted reply
    post(3, 3, parent=1, reply=True, deleted=True)  # deleted reply
    post(4, 3, parent=1, reply=True, visible=False)  # private reply
    post(5, 2, parent=1)  # quote
    post(6, 1, deleted=True)  # deleted original

    rows = [
        ("likes", "post_id, user_id, created_at", "1, 2, now()"),
        ("likes", "post_id, user_id, created_at", "1, 2, now()"),  # duplicate
        ("likes", "post_id, user_id, created_at", "1, 3, now()"),
        ("likes", "post_id, user_id, created_at", "5, 1, now()"),
        ("reposts", "post_id, user_id, created_at", "1, 2, now()"),
        ("reposts", "post_id, user_id, created_at", "1, 2, now()"),  # duplicate
        ("bookmark", 'post_id, user_id, "timestamp"', "1, 3, now()"),
        ("follower", 'user_id, follower_id, "timestamp"', "1, 2, now()"),
        ("follower", 'user_id, follower_id, "timestamp"', "1, 2, now()"),  # duplicate
        ("follower", 'user_id, follower_id, "timestamp"', "1, 3, now()"),
        ("follower", 'user_id, follower_id, "timestamp"', "2, 4, now()"),
    ]
    for table, cols, values in rows:
        conn.execute(text(f"INSERT INTO {table} ({cols}) VALUES ({values})"))


def test_migration_backfills_and_round_trips(scratch_url, monkeypatch):
    from models import Base
    from repository.counter_repository import TRUE_POST_COUNTS, TRUE_PROFILE_COUNTS

    engine = create_engine(scratch_url)
    Base.metadata.create_all(engine)
    command, cfg = _alembic(scratch_url, monkeypatch)
    command.stamp(cfg, "head")
    command.downgrade(cfg, PREVIOUS)  # legacy schema

    with engine.begin() as conn:
        cols = {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns WHERE table_name='posts'"
                )
            )
        }
        assert "like_count" not in cols
        _seed_legacy(conn)

    command.upgrade(cfg, "head")

    with engine.connect() as conn:
        q = lambda sql: conn.execute(text(sql)).all()  # noqa: E731
        # Existing likes kept, as likes; duplicates collapsed
        assert q(
            "SELECT post_id, user_id, reaction::text FROM likes ORDER BY 1, 2"
        ) == [
            (1, 2, "like"),
            (1, 3, "like"),
            (5, 1, "like"),
        ]
        assert q("SELECT count(*) FROM follower")[0][0] == 3
        assert q("SELECT count(*) FROM reposts")[0][0] == 1

        post1 = conn.execute(
            text(
                "SELECT like_count, dislike_count, repost_count, bookmark_count, "
                "reply_count, quote_count FROM posts WHERE id = 1"
            )
        ).one()
        assert tuple(post1) == (2, 0, 1, 1, 1, 1)

        profiles = dict(
            (r[0], tuple(r[1:]))
            for r in q(
                "SELECT user_id, post_count, follower_count, following_count "
                "FROM profile ORDER BY user_id"
            )
        )
        assert profiles[1] == (1, 2, 0)  # post 6 deleted, not counted
        assert profiles[2] == (1, 1, 1)  # quote counts, reply doesn't
        assert profiles[4] == (0, 0, 1)  # profile row created by the migration

        # Backfill agrees with the reconciliation definitions exactly
        for truth, table, key in (
            (TRUE_POST_COUNTS, "posts", "id"),
            (TRUE_PROFILE_COUNTS, "profile", "user_id"),
        ):
            rows = (
                conn.execute(text(truth), {"after_id": 0, "upto_id": 10**9})
                .mappings()
                .all()
            )
            for row in rows:
                stored = (
                    conn.execute(
                        text(f"SELECT * FROM {table} WHERE {key} = :i"),
                        {"i": row["id"]},
                    )
                    .mappings()
                    .one()
                )
                for field, value in row.items():
                    if field != "id":
                        assert stored[field] == value, (table, row["id"], field)

    # Unique constraint now rejects a second reaction row
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO likes (post_id, user_id, reaction, created_at) VALUES (5, 2, 'dislike', now())"
            )
        )
    with pytest.raises(Exception):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO likes (post_id, user_id, created_at) VALUES (1, 2, now())"
                )
            )

    # Downgrade drops dislikes instead of turning them into likes
    command.downgrade(cfg, PREVIOUS)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM likes")).scalar() == 3
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert (
            conn.execute(text("SELECT like_count FROM posts WHERE id = 1")).scalar()
            == 2
        )
    engine.dispose()
