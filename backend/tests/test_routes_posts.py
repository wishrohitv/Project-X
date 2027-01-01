"""/posts routes."""

import io

import pytest

from tests.conftest import sql_scalar


def data(res):
    return res.get_json()["data"]


# Create ------------------------------------------------------------------


def test_create_post_validation(client, make_user):
    u = make_user()
    assert client.post("/api/v1/posts", data={"post_title": "x"}).status_code == 401
    assert client.post("/api/v1/posts", data={}, headers=u.headers).status_code == 400
    assert (
        client.post(
            "/api/v1/posts", data={"post_title": "   "}, headers=u.headers
        ).status_code
        == 400
    )
    res = client.post(
        "/api/v1/posts?is_reply=true", data={"post_title": "r"}, headers=u.headers
    )
    assert res.status_code == 400  # reply without parent
    for bad in ('{"a": 1}', "not json", "[1, 2]"):
        res = client.post(
            "/api/v1/posts",
            data={"post_title": "x", "post_replying_to": bad},
            headers=u.headers,
        )
        assert res.status_code == 400, bad
    res = client.post(
        "/api/v1/posts?parent_post_id=99999",
        data={"post_title": "q"},
        headers=u.headers,
    )
    assert res.status_code == 404  # parent doesn't exist


def test_create_post_with_media(client, make_user, tmp_path, monkeypatch):
    import routes.v1.posts as posts_route

    monkeypatch.setattr(posts_route, "PUBLIC_DIRECTORY_POSTS", str(tmp_path))
    u = make_user()
    bad = client.post(
        "/api/v1/posts",
        data={"files": (io.BytesIO(b"x"), "a.txt", "text/plain")},
        headers=u.headers,
        content_type="multipart/form-data",
    )
    assert bad.status_code == 400
    ok = client.post(
        "/api/v1/posts",
        data={"files": (io.BytesIO(b"\x89PNG"), "a.png", "image/png")},
        headers=u.headers,
        content_type="multipart/form-data",
    )
    assert ok.status_code == 200
    pid = data(ok)["post_id"]
    assert sql_scalar("SELECT file_extension FROM posts WHERE id = :p", p=pid) == "png"
    assert len(list(tmp_path.iterdir())) == 1


# Read --------------------------------------------------------------------


def test_get_post_visibility_rules(client, make_user, api_post):
    owner, other = make_user(), make_user()
    public = api_post(owner, "public")
    private = api_post(owner, "private", post_visibility="false")

    assert client.get(f"/api/v1/posts/{public}").status_code == 200
    assert client.get(f"/api/v1/posts/{private}").status_code == 404
    assert (
        client.get(f"/api/v1/posts/{private}", headers=other.headers).status_code == 403
    )
    res = client.get(f"/api/v1/posts/{private}", headers=owner.headers)
    assert res.status_code == 200 and data(res)["post"]["visibility"] is False
    assert client.get("/api/v1/posts/99999").status_code == 404

    client.delete(f"/api/v1/posts/{public}", headers=owner.headers)
    assert client.get(f"/api/v1/posts/{public}").status_code == 404
    assert (
        client.get(f"/api/v1/posts/{public}", headers=owner.headers).status_code == 404
    )


def test_post_schema_exposes_counts_and_reaction(client, make_user, api_post):
    u = make_user()
    pid = api_post(u)
    post = data(client.get(f"/api/v1/posts/{pid}", headers=u.headers))["post"]
    for key in (
        "like_count",
        "dislike_count",
        "repost_count",
        "bookmark_count",
        "replies_count",
        "quote_count",
        "reaction",
        "is_liked",
        "is_disliked",
        "is_bookmarked",
        "is_reposted",
    ):
        assert key in post, key
    assert post["reaction"] is None


def test_user_posts_lists(client, make_user, api_post, run_jobs):
    owner, fan = make_user(), make_user()
    p1 = api_post(owner, "one")
    p2 = api_post(owner, "two")
    private = api_post(owner, "secret", post_visibility="false")
    reply = api_post(owner, "reply", parent_post_id=p1, is_reply=True)

    anon = [
        p["post"]["post_id"]
        for p in data(client.get(f"/api/v1/posts/{owner.username}"))
    ]
    assert anon == [p2, p1]  # newest first, no replies, no private
    mine = [
        p["post"]["post_id"]
        for p in data(
            client.get(f"/api/v1/posts/{owner.username}", headers=owner.headers)
        )
    ]
    assert mine == [private, p2, p1]

    replies = data(client.get(f"/api/v1/posts/{owner.username}/replies"))
    assert [p["post"]["post_id"] for p in replies] == [reply]
    assert replies[0]["post"]["parent_post"] is None  # replies hide parent here

    # Popular orders by likes
    client.post(f"/api/v1/posts/{p1}/like", headers=fan.headers)
    run_jobs()
    popular = data(client.get(f"/api/v1/posts/{owner.username}?order_by=popular"))
    assert popular[0]["post"]["post_id"] == p1

    page = data(client.get(f"/api/v1/posts/{owner.username}?limit=1&offset=1"))
    assert len(page) == 1
    assert (
        client.get(f"/api/v1/posts/{owner.username}?order_by=random").status_code == 400
    )
    assert client.get(f"/api/v1/posts/{owner.username}?limit=0").status_code == 400
    assert client.get(f"/api/v1/posts/{owner.username}?offset=-1").status_code == 400
    assert client.get("/api/v1/posts/ghost").status_code == 404


def test_user_posts_of_suspended_account(client, make_user):
    u = make_user(account_status="suspended")
    assert client.get(f"/api/v1/posts/{u.username}").status_code == 403


def test_liked_list_excludes_dislikes(client, make_user, api_post):
    owner, fan = make_user(), make_user()
    liked = api_post(owner, "liked")
    disliked = api_post(owner, "disliked")
    client.post(f"/api/v1/posts/{liked}/like", headers=fan.headers)
    client.post(f"/api/v1/posts/{disliked}/dislike", headers=fan.headers)
    res = client.get(f"/api/v1/posts/{fan.username}/liked", headers=fan.headers)
    assert [p["post"]["post_id"] for p in data(res)] == [liked]
    assert data(res)[0]["post"]["is_liked"] is True
    assert client.get(f"/api/v1/posts/{fan.username}/liked").status_code == 401


def test_bookmarked_and_templates_lists(client, make_user, api_post):
    owner, fan = make_user(), make_user()
    pid = api_post(owner)
    client.post(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
    res = client.get(f"/api/v1/posts/{fan.username}/bookmarked", headers=fan.headers)
    assert [p["post"]["post_id"] for p in data(res)] == [pid]
    assert data(res)[0]["post"]["is_bookmarked"] is True
    assert client.get(f"/api/v1/posts/{fan.username}/bookmarked").status_code == 401

    assert data(client.get(f"/api/v1/posts/{owner.username}/templates")) == []
    client.post(f"/api/v1/posts/{pid}/template", headers=owner.headers)
    templates = data(client.get(f"/api/v1/posts/{owner.username}/templates"))
    assert [p["post"]["post_id"] for p in templates] == [pid]


def test_post_replies_route(client, make_user, api_post):
    owner, other = make_user(), make_user()
    pid = api_post(owner)
    r1 = api_post(other, "r1", parent_post_id=pid, is_reply=True)
    api_post(
        other, "hidden", parent_post_id=pid, is_reply=True, post_visibility="false"
    )
    api_post(other, "quote", parent_post_id=pid)
    res = client.get(f"/api/v1/posts/{pid}/replies")
    assert [p["post"]["post_id"] for p in data(res)] == [r1]
    assert client.get(f"/api/v1/posts/{pid}/replies?limit=100").status_code == 400


# Interacted users --------------------------------------------------------


@pytest.mark.parametrize(
    "path,action",
    [
        ("liked-users", "like"),
        ("bookmarked-users", "bookmark"),
        ("reposted-users", "repost"),
    ],
)
def test_interacted_user_lists(client, make_user, api_post, path, action):
    owner, fan, viewer = make_user(), make_user(), make_user()
    pid = api_post(owner)
    url = f"/api/v1/posts/{pid}/{path}"
    assert client.get(url).status_code == 401
    assert data(client.get(url, headers=viewer.headers)) == []  # cache warmed
    client.post(f"/api/v1/posts/{pid}/{action}", headers=fan.headers)
    # The write invalidated the cached list
    rows = data(client.get(url, headers=viewer.headers))
    assert [r["user_id"] for r in rows] == [fan.id]
    assert client.get(f"{url}?limit=20", headers=viewer.headers).status_code == 400
    assert (
        client.get(f"/api/v1/posts/99999/{path}", headers=viewer.headers).status_code
        == 404
    )


def test_liked_users_excludes_dislikers(client, make_user, api_post):
    owner, liker, disliker = make_user(), make_user(), make_user()
    pid = api_post(owner)
    client.post(f"/api/v1/posts/{pid}/like", headers=liker.headers)
    client.post(f"/api/v1/posts/{pid}/dislike", headers=disliker.headers)
    rows = data(client.get(f"/api/v1/posts/{pid}/liked-users", headers=owner.headers))
    assert [r["user_id"] for r in rows] == [liker.id]


def test_quoted_users(client, make_user, api_post):
    owner, quoter = make_user(), make_user()
    pid = api_post(owner)
    api_post(quoter, "quote", parent_post_id=pid)
    api_post(owner, "reply", parent_post_id=pid, is_reply=True)
    url = f"/api/v1/posts/{pid}/qouted-users"
    assert client.get(url).status_code == 401
    assert [r["user_id"] for r in data(client.get(url, headers=owner.headers))] == [
        quoter.id
    ]
    assert client.get(f"{url}?limit=25", headers=owner.headers).status_code == 400


# Mutations ---------------------------------------------------------------


@pytest.mark.parametrize("kind", ["like", "dislike", "bookmark", "repost"])
def test_interactions_require_auth_and_existing_post(client, make_user, kind):
    u = make_user()
    assert client.post(f"/api/v1/posts/1/{kind}").status_code == 401
    assert client.delete(f"/api/v1/posts/1/{kind}").status_code == 401
    assert (
        client.post(f"/api/v1/posts/99999/{kind}", headers=u.headers).status_code == 404
    )


def test_reaction_responses(client, make_user, api_post):
    owner, fan = make_user(), make_user()
    pid = api_post(owner)
    assert data(client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers))[
        "is_liked"
    ]
    switched = data(client.post(f"/api/v1/posts/{pid}/dislike", headers=fan.headers))
    assert switched == {"reaction": "dislike", "is_liked": False, "is_disliked": True}
    assert sql_scalar("SELECT count(*) FROM likes WHERE post_id = :p", p=pid) == 1
    removed = data(client.delete(f"/api/v1/posts/{pid}/dislike", headers=fan.headers))
    assert removed["reaction"] is None
    # Viewer state in reads reflects the write immediately (cache invalidated)
    post = data(client.get(f"/api/v1/posts/{pid}", headers=fan.headers))["post"]
    assert post["reaction"] is None


def test_bookmark_and_repost_are_idempotent(client, make_user, api_post):
    owner, fan = make_user(), make_user()
    pid = api_post(owner)
    first = client.post(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
    second = client.post(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
    assert (first.status_code, second.status_code) == (201, 200)
    assert data(second) == {"is_bookmarked": True}  # was toggled off before
    assert data(
        client.delete(f"/api/v1/posts/{pid}/bookmark", headers=fan.headers)
    ) == {"is_bookmarked": False}
    assert data(client.post(f"/api/v1/posts/{pid}/repost", headers=fan.headers)) == {
        "is_reposted": True
    }
    assert data(client.post(f"/api/v1/posts/{pid}/repost", headers=fan.headers)) == {
        "is_reposted": True
    }
    assert data(client.delete(f"/api/v1/posts/{pid}/repost", headers=fan.headers)) == {
        "is_reposted": False
    }


def test_template_mark_unmark(client, make_user, api_post):
    owner, other = make_user(), make_user()
    pid = api_post(owner)
    assert client.post(f"/api/v1/posts/{pid}/template").status_code == 401
    assert (
        client.post(f"/api/v1/posts/{pid}/template", headers=other.headers).status_code
        == 404
    )
    for _ in range(2):  # idempotent
        res = client.post(f"/api/v1/posts/{pid}/template", headers=owner.headers)
        assert data(res) == {"is_template": True}
    res = client.delete(f"/api/v1/posts/{pid}/template", headers=owner.headers)
    assert data(res) == {"is_template": False}


def test_update_post(client, make_user, api_post):
    owner, other = make_user(), make_user()
    pid = api_post(owner, "before")
    url = f"/api/v1/posts/{pid}"
    assert client.patch(url, json={"title": "x"}).status_code == 401
    assert (
        client.patch(url, json={"title": "x"}, headers=other.headers).status_code == 401
    )
    assert client.patch(url, json={}, headers=owner.headers).status_code == 400
    assert client.patch(url, data="nope", headers=owner.headers).status_code == 400
    assert (
        client.patch(url, json={"age_rating": "R"}, headers=owner.headers).status_code
        == 400
    )
    assert (
        client.patch(url, json={"visibility": "yes"}, headers=owner.headers).status_code
        == 400
    )

    client.get(url)  # cache it
    res = client.patch(
        url,
        json={"title": "after", "age_rating": "NSFW", "tags": ["a"]},
        headers=owner.headers,
    )
    assert res.status_code == 200
    post = data(client.get(url))["post"]
    assert post["text"] == "after" and post["age_rating"] == "NSFW"


def test_delete_post(client, make_user, api_post):
    owner, other = make_user(), make_user()
    pid = api_post(owner)
    assert client.delete(f"/api/v1/posts/{pid}").status_code == 401
    assert (
        client.delete(f"/api/v1/posts/{pid}", headers=other.headers).status_code == 401
    )
    assert (
        client.delete(f"/api/v1/posts/{pid}", headers=owner.headers).status_code == 201
    )
    assert sql_scalar("SELECT is_deleted FROM posts WHERE id = :p", p=pid) is True


def test_report_post(client, make_user, api_post):
    owner, reporter = make_user(), make_user()
    pid = api_post(owner)
    assert client.post(f"/api/v1/posts/{pid}/report", json={}).status_code == 401
    res = client.post(
        f"/api/v1/posts/{pid}/report", json={"reason": "spam"}, headers=reporter.headers
    )
    assert res.status_code == 201
    assert (
        client.post(
            "/api/v1/posts/99999/report", json={}, headers=reporter.headers
        ).status_code
        == 404
    )
