"""
Test setup.

Database: tests that need PostgreSQL run against TEST_DATABASE_URL only and
are skipped when it isn't set. The schema there is dropped and recreated, so
never point it at a database you care about. Example:

    docker run -d --rm --name px-test-pg -e POSTGRES_PASSWORD=test \
        -e POSTGRES_DB=px_test -p 127.0.0.1:55432:5432 postgres:16-alpine
    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/px_test pytest

Redis: an in-memory fakeredis (with Lua) by default. Set TEST_REDIS_URL to
run against a real server instead; its current database is flushed per test.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.chdir(BACKEND_DIR)  # init_db_setup reads ./data/users.json

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL")

# Settings are read at import time: configure them before any app import.
# DB_URL is *always* overridden so the developer database from .env is never used.
os.environ["DATABASE_URL"] = (
    TEST_DATABASE_URL or "postgresql://invalid-test-db-not-configured/none"
)
os.environ["REDIS_URL"] = TEST_REDIS_URL or "redis://fake"
os.environ["ORIGINS"] = "*"
os.environ["WORKER_IN_PROCESS"] = "false"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["SOCKETIO_MESSAGE_QUEUE"] = "none"
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-used")


def _make_redis():
    if TEST_REDIS_URL:
        import redis

        return redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    import fakeredis

    return fakeredis.FakeRedis(decode_responses=True)


REDIS = _make_redis()
# database.py builds its client with Redis.from_url at import time
_redis_patch = patch("redis.Redis.from_url", return_value=REDIS)
_redis_patch.start()

import database  # noqa: E402

assert database.redis_client is REDIS
_redis_patch.stop()

requires_db = pytest.mark.skipif(
    not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set"
)


@pytest.fixture(autouse=True)
def _clean_redis():
    REDIS.flushdb()
    yield


@pytest.fixture
def redis_client():
    return REDIS


# Database --------------------------------------------------------------

_USER_TABLES = (
    "collection_data",
    "collections",
    "reported_posts",
    "reported_users",
    "blocked_users",
    "notifications",
    "bookmark",
    "likes",
    "reposts",
    "follower",
    "sessions",
    "posts",
    "outbox_events",
    "counter_flush_batches",
)

_schema_ready = False


def _prepare_schema():
    global _schema_ready
    if _schema_ready:
        return
    from models import Base
    from sqlalchemy import text

    with database.engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    Base.metadata.create_all(database.engine)
    from repository.init_db_setup import init_db_setup

    init_db_setup()
    _schema_ready = True


@pytest.fixture
def db():
    """Fresh data for each test; seeded roles, endpoints and bot users stay."""
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    _prepare_schema()
    from sqlalchemy import text

    with database.engine.begin() as conn:
        conn.execute(
            text(f"TRUNCATE {', '.join(_USER_TABLES)} RESTART IDENTITY CASCADE")
        )
        conn.execute(text("DELETE FROM profile WHERE user_id > 2"))
        conn.execute(text("DELETE FROM users WHERE id > 2"))
        conn.execute(
            text(
                "UPDATE profile SET post_count = 0, follower_count = 0, "
                "following_count = 0"
            )
        )
        conn.execute(text("SELECT setval('users_id_seq', 2)"))
        conn.execute(
            text("SELECT setval('profile_id_seq', (SELECT max(id) FROM profile))")
        )
    yield database


@pytest.fixture(scope="session")
def flask_app():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL not set")
    _prepare_schema()
    from app import run_app
    from flask import request, request_started

    application = run_app()
    application.config["TESTING"] = True

    def _record(sender, **extra):
        if request.url_rule is not None:
            ROUTES_HIT.add((request.url_rule.rule, request.method))

    request_started.connect(_record, application, weak=False)
    ROUTES_ALL.update(
        (rule.rule, method)
        for rule in application.url_map.iter_rules()
        if rule.endpoint != "static"
        for method in rule.methods - {"HEAD", "OPTIONS"}
    )
    return application


ROUTES_ALL: set = set()
ROUTES_HIT: set = set()


def pytest_sessionfinish(session, exitstatus):
    """
    Report routes no test requested. With STRICT_ROUTE_COVERAGE=1 a full run
    fails when any route is missing.
    """
    if not ROUTES_ALL:
        return
    missing = sorted(ROUTES_ALL - ROUTES_HIT)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter:
        reporter.write_line(
            f"Route coverage: {len(ROUTES_ALL) - len(missing)}/{len(ROUTES_ALL)}"
        )
        for rule, method in missing:
            reporter.write_line(f"  untested route: {method} {rule}")
    if missing and os.environ.get("STRICT_ROUTE_COVERAGE") == "1":
        session.exitstatus = 1


@pytest.fixture
def client(flask_app, db, queue):
    return flask_app.test_client()


@pytest.fixture
def queue(redis_client):
    from tasks import RedisQueue, set_queue

    q = RedisQueue(redis_client, name="test")
    set_queue(q)
    yield q
    set_queue(None)


@pytest.fixture
def run_jobs(queue):
    """Run every queued job, then flush counter deltas to SQL."""
    from services import counter_service
    from tasks.worker import Worker

    def _run(flush: bool = True) -> int:
        worker = Worker(queue, periodic_jobs=[])
        processed = worker.drain(include_delayed=True)
        if flush:
            counter_service.flush()
        return processed

    return _run


# Users and auth --------------------------------------------------------

_PASSWORD = "password123"
_PASSWORD_HASH = None


def _password_hash() -> bytes:
    global _PASSWORD_HASH
    if _PASSWORD_HASH is None:
        import bcrypt

        _PASSWORD_HASH = bcrypt.hashpw(_PASSWORD.encode(), bcrypt.gensalt(rounds=4))
    return _PASSWORD_HASH


class UserFactory:
    def __init__(self):
        self.n = 0

    def __call__(
        self,
        username: str | None = None,
        role: int = 3,
        is_verified: bool = True,
        account_status: str = "active",
    ):
        from database import SessionLocal
        from models import AccountStatus, Profile, Users

        self.n += 1
        username = username or f"user{self.n}"
        session = SessionLocal()
        try:
            user = Users(
                name=username.title(),
                username=username,
                email=f"{username}@example.com",
                password=_password_hash(),
                role=role,
                is_verified=is_verified,
                account_status=AccountStatus(account_status),
                profile=Profile(country="in", bio=""),
            )
            session.add(user)
            session.commit()
            return TestUser(user.id, username, role)
        finally:
            session.close()


class TestUser:
    __test__ = False  # not a test class

    def __init__(self, user_id: int, username: str, role: int):
        self.id = user_id
        self.username = username
        self.role = role
        self.password = _PASSWORD

    @property
    def headers(self) -> dict[str, str]:
        from settings import Settings
        from utils import generate_jwt_token

        token = generate_jwt_token(
            {"id": self.id, "role": self.role, "username": self.username},
            Settings.JWT_ACCESS_TOKEN_HASH_KEY,
            30,
        )
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def make_user(db):
    return UserFactory()


@pytest.fixture
def make_post(db):
    """Insert a post directly (bypasses the API and its counter events)."""

    def _make(user, text="hello", **kwargs):
        from database import SessionLocal
        from models import Posts

        session = SessionLocal()
        try:
            post = Posts(user_id=user.id, text=text, category=1, **kwargs)
            session.add(post)
            session.commit()
            return post.id
        finally:
            session.close()

    return _make


@pytest.fixture
def api_post(client, queue):
    """Create a post through POST /api/v1/posts and return its id."""

    def _make(user, text="hello world", **form):
        query = {}
        if "parent_post_id" in form:
            query["parent_post_id"] = form.pop("parent_post_id")
            query["is_reply"] = str(form.pop("is_reply", False)).lower()
        data = {"post_title": text, **form}
        res = client.post(
            "/api/v1/posts", data=data, headers=user.headers, query_string=query
        )
        assert res.status_code == 200, res.get_json()
        return res.get_json()["data"]["post_id"]

    return _make


def sql_scalar(query: str, **params):
    from sqlalchemy import text

    with database.engine.connect() as conn:
        return conn.execute(text(query), params).scalar()


def sql_row(query: str, **params):
    from sqlalchemy import text

    with database.engine.connect() as conn:
        return conn.execute(text(query), params).mappings().first()
