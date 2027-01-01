"""/feed, /search, /trending, /collections and media asset routes."""


def data(res):
    return res.get_json()["data"]


def ids(rows):
    return [r["post"]["post_id"] for r in rows]


# Feed --------------------------------------------------------------------


def test_home_feed(client, make_user, api_post):
    a, b = make_user(), make_user()
    p1 = api_post(a, "first")
    p2 = api_post(b, "second")
    api_post(a, "private", post_visibility="false")
    api_post(b, "reply", parent_post_id=p1, is_reply=True)

    assert ids(data(client.get("/api/v1/feed"))) == [p2, p1]
    assert ids(
        data(client.get("/api/v1/feed?limit=1&offset=1", headers=a.headers))
    ) == [p1]
    for bad in ("limit=0", "limit=31", "offset=-1"):
        assert client.get(f"/api/v1/feed?{bad}").status_code == 400


def test_home_feed_sees_new_posts_and_deletes(client, make_user, api_post):
    a = make_user()
    assert data(client.get("/api/v1/feed")) == []  # cached empty
    pid = api_post(a)
    assert ids(data(client.get("/api/v1/feed"))) == [pid]
    client.delete(f"/api/v1/posts/{pid}", headers=a.headers)
    assert data(client.get("/api/v1/feed")) == []


def test_template_feed(client, make_user, api_post):
    a = make_user()
    api_post(a, "plain")
    tpl = api_post(a, "template")
    client.post(f"/api/v1/posts/{tpl}/template", headers=a.headers)
    assert ids(data(client.get("/api/v1/feed?template=true"))) == [tpl]


def test_followings_feed(client, make_user, api_post):
    me, followed, stranger = make_user(), make_user(), make_user()
    assert client.get("/api/v1/feed/followings").status_code == 401
    pid = api_post(followed)
    api_post(stranger)
    assert data(client.get("/api/v1/feed/followings", headers=me.headers)) == []
    client.post(f"/api/v1/users/{followed.id}/follow", headers=me.headers)
    # Following invalidates my cached followings feed
    assert ids(data(client.get("/api/v1/feed/followings", headers=me.headers))) == [pid]
    assert (
        client.get("/api/v1/feed/followings?limit=99", headers=me.headers).status_code
        == 400
    )


def test_feed_viewer_flags(client, make_user, api_post):
    a, me = make_user(), make_user()
    pid = api_post(a)
    client.post(f"/api/v1/posts/{pid}/bookmark", headers=me.headers)
    client.post(f"/api/v1/posts/{pid}/repost", headers=me.headers)
    client.post(f"/api/v1/posts/{pid}/like", headers=me.headers)
    post = data(client.get("/api/v1/feed", headers=me.headers))[0]["post"]
    assert (post["is_bookmarked"], post["is_reposted"], post["is_liked"]) == (
        True,
        True,
        True,
    )
    anon = data(client.get("/api/v1/feed"))[0]["post"]
    assert (anon["is_bookmarked"], anon["is_reposted"], anon["reaction"]) == (
        False,
        False,
        None,
    )


# Search and trending -----------------------------------------------------


def test_search(client, make_user, api_post):
    me = make_user("searcher")
    target = make_user("findme")
    api_post(target, "looking for #memes here")
    assert client.get("/api/v1/search?q=find").status_code == 401  # auth required
    people = data(
        client.get("/api/v1/search?q=findm&filter_by=people", headers=me.headers)
    )
    assert [p["user_id"] for p in people] == [target.id]
    posts = data(
        client.get("/api/v1/search?q=memes&filter_by=post", headers=me.headers)
    )
    assert len(posts) == 1
    allres = client.get("/api/v1/search?q=findme", headers=me.headers)
    assert allres.status_code == 200
    for bad in ("q=", "q=%20", "q=x&filter_by=nope", "q=x&limit=11", "q=x&offset=-1"):
        assert (
            client.get(f"/api/v1/search?{bad}", headers=me.headers).status_code == 400
        )


def test_search_suggestion(client, make_user):
    target = make_user("suggested")
    res = client.get("/api/v1/search/suggestion?q=sugg")
    assert [u["user_id"] for u in data(res)] == [target.id]
    assert client.get("/api/v1/search/suggestion").status_code == 400


def test_trending_hashtags_and_posts(client, make_user, api_post):
    a = make_user()
    api_post(a, "#cats are great #Cats")
    api_post(a, "more #cats")
    api_post(a, "#dogs")
    api_post(a, "#secret", post_visibility="false")
    tags = data(client.get("/api/v1/trending"))
    assert tags[0] == {"word": "cats", "occur": 3}
    assert "secret" not in [t["word"] for t in tags]

    posts = data(client.get("/api/v1/trending/%23dogs/post"))
    assert len(posts) == 1
    assert client.get("/api/v1/trending/dogs/post?limit=11").status_code == 400


def test_trending_people(client, make_user, api_post, run_jobs):
    star, fan1, fan2, me = make_user(), make_user(), make_user(), make_user()
    pid = api_post(star)
    for fan in (fan1, fan2):
        client.post(f"/api/v1/users/{star.id}/follow", headers=fan.headers)
        client.post(f"/api/v1/posts/{pid}/like", headers=fan.headers)
    client.post(f"/api/v1/posts/{pid}/dislike", headers=me.headers)
    run_jobs()
    people = data(client.get("/api/v1/trending/people"))
    assert people[0]["user_id"] == star.id
    # Signed-in viewers don't see themselves
    mine = data(client.get("/api/v1/trending/people?limit=20", headers=star.headers))
    assert star.id not in [p["user_id"] for p in mine]
    assert client.get("/api/v1/trending/people?limit=0").status_code == 400


# Collections -------------------------------------------------------------


def test_collections_crud(client, make_user, api_post):
    me, other = make_user(), make_user()
    pid = api_post(other)
    assert client.post("/api/v1/collections", json={"name": "x"}).status_code == 401
    assert (
        client.post("/api/v1/collections", json={}, headers=me.headers).status_code
        == 400
    )

    res = client.post(
        "/api/v1/collections",
        json={"name": "Faves", "description": "d"},
        headers=me.headers,
    )
    assert res.status_code == 201
    cid = data(res)["id"]

    listed = data(client.get(f"/api/v1/collections/list/{me.id}", headers=me.headers))
    assert [c["id"] for c in listed] == [cid]
    assert (
        client.get(
            f"/api/v1/collections/list/{me.id}", headers=other.headers
        ).status_code
        == 403
    )

    assert (
        client.post(f"/api/v1/collections/{cid}/{pid}", headers=me.headers).status_code
        == 201
    )
    assert (
        client.post(f"/api/v1/collections/{cid}/{pid}", headers=me.headers).status_code
        == 409
    )
    assert (
        client.post(f"/api/v1/collections/{cid}/99999", headers=me.headers).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/collections/{cid}/{pid}", headers=other.headers
        ).status_code
        == 404
    )

    got = data(client.get(f"/api/v1/collections/{cid}", headers=me.headers))
    assert got["collection"]["post_count"] == 1
    assert ids(got["posts"]) == [pid]
    assert (
        client.get(f"/api/v1/collections/{cid}", headers=other.headers).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/collections/{cid}?limit=0", headers=me.headers).status_code
        == 400
    )

    res = client.patch(
        f"/api/v1/collections/{cid}", json={"name": "New"}, headers=me.headers
    )
    assert data(res)["name"] == "New"
    assert (
        client.patch(
            f"/api/v1/collections/{cid}", json={"name": " "}, headers=me.headers
        ).status_code
        == 400
    )
    assert (
        client.patch(
            f"/api/v1/collections/{cid}", json={"name": "x"}, headers=other.headers
        ).status_code
        == 404
    )

    assert (
        client.delete(
            f"/api/v1/collections/{cid}/{pid}", headers=me.headers
        ).status_code
        == 200
    )
    got = data(client.get(f"/api/v1/collections/{cid}", headers=me.headers))
    assert got["posts"] == []

    assert (
        client.delete(f"/api/v1/collections/{cid}", headers=other.headers).status_code
        == 404
    )
    assert (
        client.delete(f"/api/v1/collections/{cid}", headers=me.headers).status_code
        == 200
    )
    assert (
        client.get(f"/api/v1/collections/{cid}", headers=me.headers).status_code == 404
    )


# Media -------------------------------------------------------------------


def test_media_routes(client, make_user, api_post):
    u = make_user()
    text_only = api_post(u)
    assert client.get("/api/v1/get_post_media/99999").status_code == 404
    assert client.get(f"/api/v1/get_post_media/{text_only}").status_code == 404

    # Path traversal is refused
    assert client.get("/api/v1/post_media/..%2F.env").status_code == 404
    assert client.get("/api/v1/post_media/missing.png").status_code == 404

    res = client.get("/api/v1/user_profile/missing.png")
    assert res.status_code == 200  # falls back to the default icon
    res.close()

    res = client.get(f"/api/v1/get_profile_image/{u.username}")
    assert res.status_code == 200
    assert res.get_json()["profile_img"].endswith(f"/api/v1/user_profile/{u.username}")


def test_media_download_of_uploaded_post(client, make_user):
    import io

    import routes.v1.posts as posts_route

    u = make_user()
    ok = client.post(
        "/api/v1/posts",
        data={
            "post_title": "pic",
            "files": (io.BytesIO(b"\x89PNGdata"), "a.png", "image/png"),
        },
        headers=u.headers,
        content_type="multipart/form-data",
    )
    pid = ok.get_json()["data"]["post_id"]
    try:
        res = client.get(f"/api/v1/get_post_media/{pid}")
        assert res.status_code == 200
        assert res.data == b"\x89PNGdata"
        res.close()
        from tests.conftest import sql_scalar

        name = sql_scalar("SELECT media_public_id FROM posts WHERE id = :p", p=pid)
        served = client.get(f"/api/v1/post_media/{name}.png")
        assert served.status_code == 200
        served.close()
    finally:
        import os

        from tests.conftest import sql_scalar

        name = sql_scalar("SELECT media_public_id FROM posts WHERE id = :p", p=pid)
        path = os.path.join(posts_route.PUBLIC_DIRECTORY_POSTS, f"{name}.png")
        if os.path.exists(path):
            os.remove(path)
