"""Notification jobs, dedupe/anti-spam, and the /notifications routes."""

from unittest.mock import patch

from tests.conftest import sql_scalar


def notif_count(kind=None, user_id=None):
    q = "SELECT count(*) FROM notifications WHERE true"
    params = {}
    if kind:
        q += " AND type = :t"
        params["t"] = kind
    if user_id:
        q += " AND user_id = :u"
        params["u"] = user_id
    return sql_scalar(q, **params)


def test_like_toggle_spam_creates_one_notification(
    client, make_user, api_post, run_jobs
):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    for _ in range(5):
        client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
        client.post(f"/api/v1/posts/{pid}/dislike", headers=fan.headers)
        client.delete(f"/api/v1/posts/{pid}/dislike", headers=fan.headers)
    run_jobs()
    assert notif_count("like", author.id) == 1


def test_dislike_does_not_notify(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    client.post(f"/api/v1/posts/{pid}/dislike", headers=fan.headers)
    run_jobs()
    assert notif_count("like") == 0


def test_no_self_notifications(client, make_user, api_post, run_jobs):
    author = make_user()
    pid = api_post(author, f"note to self @{author.username}")
    client.post(f"/api/v1/posts/{pid}/like", headers=author.headers)
    client.post(f"/api/v1/posts/{pid}/repost", headers=author.headers)
    run_jobs()
    assert notif_count() == 0


def test_repost_notifies_on_repost_not_on_undo(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    client.post(f"/api/v1/posts/{pid}/repost", headers=fan.headers)
    run_jobs()
    assert notif_count("repost", author.id) == 1
    client.delete(f"/api/v1/posts/{pid}/repost", headers=fan.headers)
    client.post(f"/api/v1/posts/{pid}/repost", headers=fan.headers)
    run_jobs()
    assert notif_count("repost", author.id) == 1  # deduped


def test_follow_unfollow_loop_notifies_once(client, make_user, run_jobs):
    a, b = make_user(), make_user()
    for _ in range(3):
        client.post(f"/api/v1/users/{a.id}/follow", headers=b.headers)
        client.delete(f"/api/v1/users/{a.id}/follow", headers=b.headers)
    run_jobs()
    assert notif_count("follow", a.id) == 1


def test_mentions_and_replies(client, make_user, api_post, run_jobs):
    author, m1, m2, replier = make_user(), make_user(), make_user(), make_user()
    long_text = f"hey @{m1.username} @{m2.username} @{m1.username} @nobody " + "x" * 300
    pid = api_post(author, long_text)
    run_jobs()
    assert notif_count("mention", m1.id) == 1  # repeated mention -> one row
    assert notif_count("mention", m2.id) == 1
    notice = client.get("/api/v1/notifications", headers=m1.headers).get_json()["data"][
        0
    ]
    # Preview is the first 150 characters (was the single character at index 150)
    assert notice["notice"]["text"] == long_text[:150]
    assert notice["user"]["username"] == author.username

    # A reply in the thread notifies thread participants with type "reply"
    api_post(
        replier,
        "reply",
        parent_post_id=pid,
        is_reply=True,
        post_replying_to=f'["{author.username}", "{replier.username}"]',
    )
    run_jobs()
    assert notif_count("reply", author.id) == 1
    assert notif_count("reply", replier.id) == 0  # not to themselves


def test_mention_lookup_is_one_query(make_user, db):
    from database import engine
    from sqlalchemy import event
    from tasks.interface.notification_interface import reply_n_mention

    author = make_user()
    others = [make_user() for _ in range(6)]
    text = " ".join(f"@{u.username}" for u in others)
    statements = []

    def count(conn, cursor, statement, *args):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        reply_n_mention(None, 1, author.id, None, text)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(statements) == 1  # was one SELECT per mentioned user
    assert notif_count("mention") == 6


def test_job_retry_does_not_duplicate_notification(make_user, make_post, db):
    from tasks.interface.notification_interface import like

    author, fan = make_user(), make_user()
    pid = make_post(author)
    like(pid, fan.id)
    like(pid, fan.id)  # redelivered job
    assert notif_count("like") == 1


def test_socket_push_failure_does_not_fail_job(make_user, make_post, db):
    from tasks.interface import notification_interface

    author, fan = make_user(), make_user()
    pid = make_post(author)
    with patch.object(
        notification_interface.socketio, "emit", side_effect=RuntimeError("down")
    ):
        notification_interface.like(pid, fan.id)  # must not raise
    assert notif_count("like") == 1


def test_socket_push_targets_recipient_room(make_user, make_post, db):
    from tasks.interface import notification_interface

    author, fan = make_user(), make_user()
    pid = make_post(author)
    with patch.object(notification_interface.socketio, "emit") as emit:
        notification_interface.like(pid, fan.id)
        notification_interface.like(pid, fan.id)
    assert emit.call_count == 1  # only for the inserted row
    assert emit.call_args.kwargs["to"] == str(author.id)
    assert emit.call_args.kwargs["namespace"] == "/notifications"


def test_socket_server_joins_string_room():
    from services.socket_service import NotificationServer
    from settings import Settings
    from utils import generate_jwt_token

    token = generate_jwt_token(
        {"id": 42, "role": 3}, Settings.JWT_ACCESS_TOKEN_HASH_KEY, 5
    )
    with (
        patch("services.socket_service.join_room") as join,
        patch("services.socket_service.emit"),
    ):
        NotificationServer().on_auth_connect({"access_token": token})
    join.assert_called_once_with("42")
    assert NotificationServer().on_auth_connect({}) is False
    assert NotificationServer().on_auth_connect({"access_token": "garbage"}) is False


def test_suggestion_batch(make_user, make_post, db):
    from tasks.interface.notification_interface import suggestion

    a, b = make_user(), make_user()
    pid = make_post(a)
    suggestion(pid, [a.id, b.id, b.id], "check this")
    assert notif_count("suggestion") == 2


# Routes ------------------------------------------------------------------


def test_list_requires_auth(client):
    assert client.get("/api/v1/notifications").status_code == 401
    assert client.get("/api/v1/notifications/unread-count").status_code == 401
    assert client.patch("/api/v1/notifications/1/clicked").status_code == 401


def test_empty_list_is_200(client, make_user):
    res = client.get("/api/v1/notifications", headers=make_user().headers)
    assert res.status_code == 200
    assert res.get_json()["data"] == []


def test_list_pagination_and_validation(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    for i in range(3):
        pid = api_post(author, f"post {i}")
        client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
    run_jobs()
    h = author.headers
    first = client.get("/api/v1/notifications?limit=2", headers=h).get_json()["data"]
    second = client.get("/api/v1/notifications?limit=2&offset=2", headers=h).get_json()[
        "data"
    ]
    assert len(first) == 2 and len(second) == 1
    assert {n["id"] for n in first}.isdisjoint({n["id"] for n in second})
    # Newest first
    assert first[0]["notice"]["text"] == "post 2"
    for bad in ("limit=0", "limit=51", "offset=-1"):
        assert client.get(f"/api/v1/notifications?{bad}", headers=h).status_code == 400


def test_mention_filter(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(fan, f"hi @{author.username}")
    client.post(f"/api/v1/posts/{pid}/like", headers=author.headers)
    own = api_post(author)
    client.post(f"/api/v1/posts/{own}/like", headers=fan.headers)
    run_jobs()
    all_ = client.get("/api/v1/notifications", headers=author.headers).get_json()[
        "data"
    ]
    mentions = client.get(
        "/api/v1/notifications?mention=true", headers=author.headers
    ).get_json()["data"]
    assert {n["type"] for n in all_} == {"mention", "like"}
    assert [n["type"] for n in mentions] == ["mention"]


def test_mark_read_unread_count_and_cache(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
    run_jobs()
    h = author.headers
    assert client.get("/api/v1/notifications/unread-count", headers=h).get_json()[
        "data"
    ] == {"count": 1}
    listed = client.get("/api/v1/notifications", headers=h).get_json()[
        "data"
    ]  # cached now
    nid = listed[0]["id"]
    assert listed[0]["read_at"] is None

    assert (
        client.patch(f"/api/v1/notifications/{nid}/clicked", headers=h).status_code
        == 200
    )
    assert (
        client.patch(f"/api/v1/notifications/{nid}/clicked", headers=h).status_code
        == 409
    )
    assert client.get("/api/v1/notifications/unread-count", headers=h).get_json()[
        "data"
    ] == {"count": 0}
    # The cached list was invalidated by the read
    again = client.get("/api/v1/notifications", headers=h).get_json()["data"]
    assert again[0]["read_at"] is not None


def test_cannot_mark_someone_elses_notification(client, make_user, api_post, run_jobs):
    author, fan = make_user(), make_user()
    pid = api_post(author)
    client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
    run_jobs()
    nid = sql_scalar("SELECT id FROM notifications LIMIT 1")
    assert (
        client.patch(
            f"/api/v1/notifications/{nid}/clicked", headers=fan.headers
        ).status_code
        == 400
    )


def test_new_notification_invalidates_cached_list(
    client, make_user, api_post, run_jobs
):
    author, fan = make_user(), make_user()
    h = author.headers
    assert client.get("/api/v1/notifications", headers=h).get_json()["data"] == []
    pid = api_post(author)
    client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
    run_jobs()
    assert len(client.get("/api/v1/notifications", headers=h).get_json()["data"]) == 1
