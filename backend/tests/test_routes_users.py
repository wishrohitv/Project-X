"""/users routes."""

import io

import pytest

from tests.conftest import sql_scalar


def test_profile_public_and_private_fields(client, make_user, api_post, run_jobs):
    owner, viewer = make_user(), make_user()
    api_post(owner)
    run_jobs()

    anon = client.get(f"/api/v1/users/{owner.username}")
    assert anon.status_code == 200
    data = anon.get_json()["data"]
    assert data["user_id"] == owner.id
    assert data["email"] == ""  # only the owner sees their email
    assert data["post_count"] == 1
    assert data["is_following"] is False

    me = client.get(f"/api/v1/users/{owner.username}", headers=owner.headers)
    assert me.get_json()["data"]["email"] == f"{owner.username}@example.com"

    client.post(f"/api/v1/users/{owner.id}/follow", headers=viewer.headers)
    res = client.get(f"/api/v1/users/{owner.username}", headers=viewer.headers)
    assert res.get_json()["data"]["is_following"] is True


def test_profile_lookup_by_id_and_not_found(client, make_user):
    user = make_user()
    res = client.get(f"/api/v1/users/anything?user_id={user.id}")
    assert res.get_json()["data"]["username"] == user.username
    assert client.get("/api/v1/users/ghost").status_code == 404


def test_update_user(client, make_user):
    user = make_user()
    assert client.put("/api/v1/users", json={"name": "X"}).status_code == 401
    res = client.put(
        "/api/v1/users",
        json={"name": "Renamed", "bio": "hi", "country": "fr", "age": "30"},
        headers=user.headers,
    )
    assert res.status_code == 201
    data = client.get(f"/api/v1/users/{user.username}").get_json()["data"]
    assert (data["name"], data["bio"], data["country"]) == ("Renamed", "hi", "fr")
    # Empty strings clear bio and country
    client.put("/api/v1/users", json={"bio": "", "country": ""}, headers=user.headers)
    data = client.get(f"/api/v1/users/{user.username}").get_json()["data"]
    assert (data["bio"], data["country"]) == ("", "")


@pytest.mark.parametrize("age", ["abc", True, 1.5, [1]])
def test_update_user_rejects_bad_age(client, make_user, age):
    res = client.put("/api/v1/users", json={"age": age}, headers=make_user().headers)
    assert res.status_code == 400


def test_profile_image_upload(client, make_user, tmp_path, monkeypatch):
    import repository.user_repository as repo
    import routes.v1.users as users_route

    monkeypatch.setattr(users_route, "PUBLIC_DIRECTORY_PROFILES", str(tmp_path))
    monkeypatch.setattr(repo, "PUBLIC_DIRECTORY_PROFILES", str(tmp_path))
    user = make_user()

    bad = client.put(
        "/api/v1/users/profile_img",
        data={"file": (io.BytesIO(b"text"), "notes.txt", "text/plain")},
        headers=user.headers,
        content_type="multipart/form-data",
    )
    assert bad.status_code == 400

    big = client.put(
        "/api/v1/users/profile_img",
        data={"file": (io.BytesIO(b"0" * (2 * 1024 * 1024 + 1)), "a.png", "image/png")},
        headers=user.headers,
        content_type="multipart/form-data",
    )
    assert big.status_code == 400

    ok = client.put(
        "/api/v1/users/profile_img",
        data={"file": (io.BytesIO(b"\x89PNG fake"), "a.png", "image/png")},
        headers=user.headers,
        content_type="multipart/form-data",
    )
    assert ok.status_code == 201
    assert len(list(tmp_path.iterdir())) == 1
    assert client.put("/api/v1/users/profile_img").status_code == 401


def test_delete_account_requires_auth(client):
    assert client.delete("/api/v1/users").status_code == 401


@pytest.mark.xfail(
    reason="DELETE /users handler is not implemented (raises)", strict=True
)
def test_delete_account(client, make_user):
    assert (
        client.delete("/api/v1/users", headers=make_user().headers).status_code == 200
    )


def test_follow_validation(client, make_user):
    a, b = make_user(), make_user()
    assert client.post(f"/api/v1/users/{a.id}/follow").status_code == 401
    assert (
        client.post(f"/api/v1/users/{a.id}/follow", headers=a.headers).status_code
        == 409
    )
    assert (
        client.post("/api/v1/users/99999/follow", headers=a.headers).status_code == 404
    )
    assert (
        client.delete(f"/api/v1/users/{a.id}/follow", headers=a.headers).status_code
        == 409
    )
    res = client.post(f"/api/v1/users/{b.id}/follow", headers=a.headers)
    assert res.status_code == 201 and res.get_json()["data"] == {"is_following": True}
    res = client.delete(f"/api/v1/users/{b.id}/follow", headers=a.headers)
    assert res.get_json()["data"] == {"is_following": False}


def test_followers_and_followings_lists(client, make_user):
    target = make_user()
    fans = [make_user() for _ in range(3)]
    for fan in fans:
        client.post(f"/api/v1/users/{target.id}/follow", headers=fan.headers)
    viewer = fans[0]
    client.post(f"/api/v1/users/{fans[1].id}/follow", headers=viewer.headers)

    res = client.get(f"/api/v1/users/{target.id}/followers", headers=viewer.headers)
    assert res.status_code == 200
    rows = res.get_json()["data"]
    assert {r["user_id"] for r in rows} == {f.id for f in fans}
    flags = {r["user_id"]: r["is_following"] for r in rows}
    assert flags[fans[1].id] is True and flags[fans[2].id] is False

    page1 = client.get(
        f"/api/v1/users/{target.id}/followers?limit=2", headers=viewer.headers
    ).get_json()["data"]
    page2 = client.get(
        f"/api/v1/users/{target.id}/followers?limit=2&offset=2", headers=viewer.headers
    ).get_json()["data"]
    assert len(page1) == 2 and len(page2) == 1
    assert {r["user_id"] for r in page1}.isdisjoint({r["user_id"] for r in page2})

    followings = client.get(
        f"/api/v1/users/{viewer.id}/followings", headers=viewer.headers
    ).get_json()["data"]
    assert {r["user_id"] for r in followings} == {target.id, fans[1].id}

    for bad in ("limit=0", "limit=31", "offset=-1"):
        url = f"/api/v1/users/{target.id}/followers?{bad}"
        assert client.get(url, headers=viewer.headers).status_code == 400
    assert client.get(f"/api/v1/users/{target.id}/followers").status_code == 401
    assert client.get(f"/api/v1/users/{target.id}/followings").status_code == 401


def test_follower_list_cache_invalidated_on_follow(client, make_user):
    target, fan, viewer = make_user(), make_user(), make_user()
    url = f"/api/v1/users/{target.id}/followers"
    assert client.get(url, headers=viewer.headers).get_json()["data"] == []
    client.post(f"/api/v1/users/{target.id}/follow", headers=fan.headers)
    assert len(client.get(url, headers=viewer.headers).get_json()["data"]) == 1


def test_block_unblock_and_blocked_list(client, make_user):
    a, b = make_user(), make_user()
    assert (
        client.post(f"/api/v1/users/{a.id}/block", headers=a.headers).status_code == 409
    )
    assert (
        client.post("/api/v1/users/99999/block", headers=a.headers).status_code == 404
    )
    assert (
        client.post(f"/api/v1/users/{b.id}/block", headers=a.headers).status_code == 201
    )
    assert (
        client.post(f"/api/v1/users/{b.id}/block", headers=a.headers).status_code == 409
    )

    blocked = client.get(f"/api/v1/users/{a.id}/blocked", headers=a.headers)
    assert [r["user_id"] for r in blocked.get_json()["data"]] == [b.id]
    # Only the owner can see the list
    assert (
        client.get(f"/api/v1/users/{a.id}/blocked", headers=b.headers).status_code
        == 403
    )
    assert (
        client.get(
            f"/api/v1/users/{a.id}/blocked?limit=0", headers=a.headers
        ).status_code
        == 400
    )

    assert (
        client.delete(f"/api/v1/users/{b.id}/block", headers=a.headers).status_code
        == 200
    )
    assert (
        client.delete(f"/api/v1/users/{b.id}/block", headers=a.headers).status_code
        == 409
    )
    assert (
        client.delete(f"/api/v1/users/{a.id}/block", headers=a.headers).status_code
        == 409
    )
    assert (
        client.get(f"/api/v1/users/{a.id}/blocked", headers=a.headers).get_json()[
            "data"
        ]
        == []
    )


def test_report_user(client, make_user):
    a, b = make_user(), make_user()
    assert client.post(f"/api/v1/users/{b.id}/report", json={}).status_code == 401
    res = client.post(
        f"/api/v1/users/{b.id}/report", json={"reason": "spam"}, headers=a.headers
    )
    assert res.status_code == 201
    assert (
        sql_scalar("SELECT description FROM reported_users WHERE user_id = :u", u=b.id)
        == "spam"
    )


def test_avatar_redirects(client, make_user):
    user = make_user()
    res = client.get(f"/api/v1/users/{user.username}/avatar")
    assert res.status_code == 302
    assert "/api/v1/user_profile/default" in res.headers["Location"]
    missing = client.get("/api/v1/users/ghost/avatar")
    assert missing.status_code == 302
