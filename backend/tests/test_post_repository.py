"""
Repository-level tests: _user_posts, _query_posts (feed_repository) and
_get_user_profile (user_repository) read the counter columns, not aggregates.

Replaces the old mock-based version, whose suspended-account and
valid-options cases were already failing (they used a plain string for the
account status and look_for values the function never accepted).
"""

import json

import pytest
from sqlalchemy import event

from tests.conftest import sql_scalar


@pytest.fixture
def ctx(flask_app, db, queue):
    with flask_app.test_request_context("/"):
        yield


def _body(response):
    return json.loads(response.get_data())["data"]


def test_user_posts_invalid_look_for(ctx):
    from repository.post_repository import _user_posts
    from utils import BadRequestError

    with pytest.raises(BadRequestError):
        _user_posts(username="anyone", look_for="invalid_option")


def test_user_posts_user_not_found(ctx):
    from repository.post_repository import _user_posts
    from utils import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        _user_posts(username="nonexistent_user")


@pytest.mark.parametrize("status", ["suspended", "banned", "deleted"])
def test_user_posts_blocked_accounts(ctx, make_user, status):
    from repository.post_repository import _user_posts
    from utils import ForbiddenError

    user = make_user(account_status=status)
    with pytest.raises(ForbiddenError):
        _user_posts(username=user.username)


@pytest.mark.parametrize(
    "look_for",
    ["posts", "replied_posts", "bookmarked_posts", "liked_posts", "template_posts"],
)
def test_user_posts_valid_look_for_options(ctx, make_user, look_for):
    from repository.post_repository import _user_posts

    user = make_user()
    res = _user_posts(username=user.username, look_for=look_for)
    assert res.status_code == 200 and _body(res) == []


def _count_selects(fn):
    from database import engine

    statements = []

    def listener(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return result, statements


def test_query_posts_reads_counter_columns(ctx, make_user, make_post):
    """One SELECT per page, and no COUNT() aggregation in it."""
    from models import Posts
    from repository.feed_repository import _query_posts

    user = make_user()
    for i in range(5):
        make_post(user, f"p{i}")
    from database import engine
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE posts SET like_count = 7, dislike_count = 2"))

    rows, statements = _count_selects(
        lambda: _query_posts([Posts.is_deleted.is_(False)], session_user_id=user.id)
    )
    assert len(rows) == 5
    assert rows[0]["post"]["like_count"] == 7 and rows[0]["post"]["dislike_count"] == 2
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1
    assert "count(" not in selects[0].lower()


def test_query_posts_pagination_is_stable_on_equal_timestamps(
    ctx, make_user, make_post
):
    from database import engine
    from models import Posts
    from repository.feed_repository import _query_posts
    from sqlalchemy import text

    user = make_user()
    ids = [make_post(user) for _ in range(6)]
    with engine.begin() as conn:
        conn.execute(text("UPDATE posts SET created_at = '2026-01-01T00:00:00Z'"))
    seen = []
    for offset in (0, 2, 4):
        page = _query_posts([Posts.is_deleted.is_(False)], offset=offset, limit=2)
        seen += [r["post"]["post_id"] for r in page]
    assert seen == sorted(ids, reverse=True)


def test_get_user_profile_reads_counter_columns(ctx, make_user):
    from database import engine
    from repository.user_repository import _get_user_profile
    from sqlalchemy import text

    user = make_user()
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE profile SET post_count = 3, follower_count = 5, "
                "following_count = 8 WHERE user_id = :u"
            ),
            {"u": user.id},
        )
    res, statements = _count_selects(lambda: _get_user_profile(_user_id=user.id))
    data = _body(res)
    assert (data["post_count"], data["follower_count"], data["following_count"]) == (
        3,
        5,
        8,
    )
    assert not any("count(" in s.lower() for s in statements)


def test_get_user_profile_without_criteria(ctx):
    from repository.user_repository import _get_user_profile
    from utils import BadRequestError

    with pytest.raises(BadRequestError):
        _get_user_profile()


def test_user_profile_error_does_not_leak_sql(ctx, monkeypatch):
    import repository.user_repository as repo
    from utils import InternalServerError

    class Broken:
        def execute(self, *a, **k):
            raise RuntimeError("SELECT secret FROM internal_table")

        def close(self):
            pass

    monkeypatch.setattr(repo, "SessionLocal", lambda: Broken())
    with pytest.raises(InternalServerError) as err:
        repo._get_user_profile(_user_id=1)
    assert "secret" not in err.value.description


def test_set_reaction_rejects_unknown_post(ctx, make_user):
    from models import ReactionType
    from repository.post_repository import _set_reaction
    from utils import ResourceNotFoundError

    with pytest.raises(ResourceNotFoundError):
        _set_reaction(make_user().id, 424242, ReactionType.like)
    assert sql_scalar("SELECT count(*) FROM outbox_events") == 0


def test_toggle_helpers_keep_backward_compatible_behavior(ctx, make_user, make_post):
    from repository.post_repository import (
        _post_toggle_bookmark,
        _post_toggle_like,
        _repost_post,
    )

    owner, fan = make_user(), make_user()
    pid = make_post(owner)
    assert _body(_post_toggle_like(fan.id, pid))["is_liked"] is True
    assert _body(_post_toggle_like(fan.id, pid))["is_liked"] is False
    assert _body(_post_toggle_bookmark(fan.id, pid)) == {"is_bookmarked": True}
    assert _body(_post_toggle_bookmark(fan.id, pid)) == {"is_bookmarked": False}
    assert _body(_repost_post(pid, fan.id)) == {"is_reposted": True}
    assert _body(_repost_post(pid, fan.id)) == {"is_reposted": False}
