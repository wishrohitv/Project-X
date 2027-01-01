"""
Counter accuracy through the real API, queue, worker and flush: reactions
(toggles, switches, concurrency), bookmarks, reposts, replies, quotes,
deletes, visibility changes, follows, and the outbox under Redis failure.
"""

import threading

import pytest

from tests.conftest import sql_row, sql_scalar


def post_counts(post_id):
    return dict(
        sql_row(
            "SELECT like_count, dislike_count, repost_count, bookmark_count, "
            "reply_count, quote_count FROM posts WHERE id = :i",
            i=post_id,
        )
    )


def profile_counts(user_id):
    return dict(
        sql_row(
            "SELECT post_count, follower_count, following_count FROM profile "
            "WHERE user_id = :u",
            u=user_id,
        )
    )


def react(client, user, post_id, method, kind):
    res = client.open(
        f"/api/v1/posts/{post_id}/{kind}", method=method, headers=user.headers
    )
    assert res.status_code == 200, res.get_json()
    return res.get_json()["data"]


def test_like_dislike_toggle_and_switch(client, make_user, api_post, run_jobs):
    author, u1, u2 = make_user(), make_user(), make_user()
    pid = api_post(author)

    assert react(client, u1, pid, "POST", "like") == {
        "reaction": "like",
        "is_liked": True,
        "is_disliked": False,
    }
    react(client, u2, pid, "POST", "dislike")
    run_jobs()
    assert post_counts(pid)["like_count"] == 1
    assert post_counts(pid)["dislike_count"] == 1

    # Switch like -> dislike: -1 like, +1 dislike in one event
    assert react(client, u1, pid, "POST", "dislike")["reaction"] == "dislike"
    run_jobs()
    assert (post_counts(pid)["like_count"], post_counts(pid)["dislike_count"]) == (0, 2)

    # Switch back dislike -> like
    react(client, u1, pid, "POST", "like")
    run_jobs()
    assert (post_counts(pid)["like_count"], post_counts(pid)["dislike_count"]) == (1, 1)

    # Removing
    assert react(client, u1, pid, "DELETE", "like")["reaction"] is None
    assert react(client, u2, pid, "DELETE", "dislike")["reaction"] is None
    run_jobs()
    assert (post_counts(pid)["like_count"], post_counts(pid)["dislike_count"]) == (0, 0)


def test_repeated_requests_are_idempotent(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    for _ in range(3):
        react(client, fan, pid, "POST", "like")
    run_jobs()
    assert post_counts(pid)["like_count"] == 1

    # DELETE /dislike while holding a like leaves the like alone
    assert react(client, fan, pid, "DELETE", "dislike")["reaction"] == "like"
    for _ in range(3):
        react(client, fan, pid, "DELETE", "like")
    run_jobs()
    assert post_counts(pid)["like_count"] == 0
    assert sql_scalar("SELECT count(*) FROM likes") == 0


def test_rapid_toggling_coalesces_to_the_final_state(
    client, make_user, api_post, run_jobs
):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    sequence = ["like", "dislike", "like", "unlike", "dislike", "like"]
    for step in sequence:
        if step == "unlike":
            react(client, fan, pid, "DELETE", "like")
        else:
            react(client, fan, pid, "POST", step)
    run_jobs()
    assert (post_counts(pid)["like_count"], post_counts(pid)["dislike_count"]) == (1, 0)
    # All of it landed in a single counter batch
    assert sql_scalar("SELECT count(*) FROM counter_flush_batches") == 1


def test_concurrent_likes_by_same_user_count_once(
    flask_app, client, make_user, api_post, run_jobs
):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    barrier = threading.Barrier(8)
    codes = []

    def hit():
        c = flask_app.test_client()
        barrier.wait()
        codes.append(
            c.post(f"/api/v1/posts/{pid}/like", headers=fan.headers).status_code
        )

    threads = [threading.Thread(target=hit) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [200] * 8
    run_jobs()
    assert sql_scalar("SELECT count(*) FROM likes WHERE post_id = :p", p=pid) == 1
    assert post_counts(pid)["like_count"] == 1


def test_concurrent_likes_by_many_users(
    flask_app, client, make_user, api_post, run_jobs
):
    author = make_user()
    fans = [make_user() for _ in range(10)]
    pid = api_post(author)
    barrier = threading.Barrier(len(fans))

    def hit(user):
        c = flask_app.test_client()
        barrier.wait()
        c.post(f"/api/v1/posts/{pid}/like", headers=user.headers)

    threads = [threading.Thread(target=hit, args=(u,)) for u in fans]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    run_jobs()
    assert post_counts(pid)["like_count"] == 10


def test_bookmark_and_repost_counts(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    for _ in range(2):
        client.post(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
        client.post(f"/api/v1/posts/{pid}/repost", headers=fan.headers)
    run_jobs()
    assert post_counts(pid)["bookmark_count"] == 1
    assert post_counts(pid)["repost_count"] == 1

    for _ in range(2):
        client.delete(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
        client.delete(f"/api/v1/posts/{pid}/repost", headers=fan.headers)
    run_jobs()
    assert post_counts(pid)["bookmark_count"] == 0
    assert post_counts(pid)["repost_count"] == 0


def test_reply_and_quote_counts_follow_visibility_and_deletes(
    client, make_user, api_post, run_jobs
):
    author, other = make_user(), make_user()
    pid = api_post(author)
    reply_id = api_post(other, "a reply", parent_post_id=pid, is_reply=True)
    quote_id = api_post(other, "a quote", parent_post_id=pid)
    api_post(
        other,
        "private reply",
        parent_post_id=pid,
        is_reply=True,
        post_visibility="false",
    )
    run_jobs()
    assert post_counts(pid)["reply_count"] == 1  # private reply not counted
    assert post_counts(pid)["quote_count"] == 1
    # post_count counts originals and quotes, not replies
    assert profile_counts(other.id)["post_count"] == 1
    assert profile_counts(author.id)["post_count"] == 1

    # Hiding and re-showing a reply moves the parent count
    client.patch(
        f"/api/v1/posts/{reply_id}", json={"visibility": False}, headers=other.headers
    )
    run_jobs()
    assert post_counts(pid)["reply_count"] == 0
    client.patch(
        f"/api/v1/posts/{reply_id}", json={"visibility": True}, headers=other.headers
    )
    run_jobs()
    assert post_counts(pid)["reply_count"] == 1

    # Deleting twice decrements once
    for _ in range(2):
        assert (
            client.delete(
                f"/api/v1/posts/{quote_id}", headers=other.headers
            ).status_code
            == 201
        )
    client.delete(f"/api/v1/posts/{reply_id}", headers=other.headers)
    run_jobs()
    assert post_counts(pid)["quote_count"] == 0
    assert post_counts(pid)["reply_count"] == 0
    assert profile_counts(other.id)["post_count"] == 0


def test_follow_counts(client, make_user, run_jobs):
    a, b, c = make_user(), make_user(), make_user()
    client.post(f"/api/v1/users/{a.id}/follow", headers=b.headers)
    client.post(f"/api/v1/users/{a.id}/follow", headers=c.headers)
    assert (
        client.post(f"/api/v1/users/{a.id}/follow", headers=c.headers).status_code
        == 409
    )
    run_jobs()
    assert profile_counts(a.id)["follower_count"] == 2
    assert profile_counts(b.id)["following_count"] == 1

    client.delete(f"/api/v1/users/{a.id}/follow", headers=b.headers)
    assert (
        client.delete(f"/api/v1/users/{a.id}/follow", headers=b.headers).status_code
        == 409
    )
    run_jobs()
    assert profile_counts(a.id)["follower_count"] == 1
    assert profile_counts(b.id)["following_count"] == 0

    res = client.get(f"/api/v1/users/{a.username}", headers=b.headers)
    body = res.get_json()["data"]
    assert body["follower_count"] == 1 and body["following_count"] == 0


def test_counts_in_api_responses_after_flush(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    # Warm the caches first: the flush must invalidate them
    client.get(f"/api/v1/posts/{pid}", headers=fan.headers)
    client.get("/api/v1/feed", headers=author.headers)

    react(client, fan, pid, "POST", "dislike")
    run_jobs()

    post = client.get(f"/api/v1/posts/{pid}", headers=fan.headers).get_json()["data"][
        "post"
    ]
    assert post["dislike_count"] == 1 and post["like_count"] == 0
    assert post["reaction"] == "dislike" and post["is_disliked"] is True
    assert post["is_liked"] is False

    feed = client.get("/api/v1/feed", headers=author.headers).get_json()["data"]
    assert feed[0]["post"]["dislike_count"] == 1
    assert feed[0]["post"]["reaction"] is None  # author hasn't reacted


def test_reaction_survives_redis_outage_via_outbox_relay(
    client, make_user, api_post, run_jobs, queue, monkeypatch
):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    run_jobs()

    def redis_down(*a, **k):
        raise ConnectionError("redis down")

    monkeypatch.setattr(queue, "enqueue", redis_down)
    react(client, fan, pid, "POST", "like")  # the write still succeeds
    assert (
        sql_scalar("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") == 2
    )
    monkeypatch.undo()

    run_jobs()
    assert post_counts(pid)["like_count"] == 0  # event still parked in the outbox

    from tasks import outbox

    assert outbox.relay(min_age_seconds=0) == 2
    run_jobs()
    assert post_counts(pid)["like_count"] == 1
    assert (
        sql_scalar("SELECT count(*) FROM outbox_events WHERE published_at IS NULL") == 0
    )


def test_outbox_republish_does_not_double_count(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    react(client, fan, pid, "POST", "like")
    run_jobs()

    # Relay republishes already-published rows (i.e. crash before stamping)
    from database import engine
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("UPDATE outbox_events SET published_at = NULL"))
    from tasks import outbox

    outbox.relay(min_age_seconds=0)
    run_jobs()
    assert post_counts(pid)["like_count"] == 1
    assert sql_scalar("SELECT count(*) FROM notifications WHERE type = 'like'") == 1


def test_rolled_back_write_emits_no_event(client, make_user, run_jobs):
    fan = make_user()
    res = client.post("/api/v1/posts/999999/like", headers=fan.headers)
    assert res.status_code == 404
    assert sql_scalar("SELECT count(*) FROM outbox_events") == 0


@pytest.mark.parametrize("kind", ["like", "dislike", "bookmark", "repost"])
def test_interactions_with_private_or_deleted_posts_are_404(
    client, make_user, api_post, kind
):
    author, other = make_user(), make_user()
    private = api_post(author, post_visibility="false")
    deleted = api_post(author)
    client.delete(f"/api/v1/posts/{deleted}", headers=author.headers)
    for pid in (private, deleted):
        res = client.post(f"/api/v1/posts/{pid}/{kind}", headers=other.headers)
        assert res.status_code == 404
    # The owner may react to their own private post
    assert client.post(
        f"/api/v1/posts/{private}/{kind}", headers=author.headers
    ).status_code in (200, 201)
