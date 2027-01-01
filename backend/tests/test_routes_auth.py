"""/auth routes and the auth middleware (tokens, roles, account status)."""

from unittest.mock import patch

import pytest

from tests.conftest import sql_scalar

MOBILE = {"x-client-type": "mobile"}


def signup(client, **overrides):
    body = {
        "name": "New Person",
        "username": "newbie",
        "email": "newbie@example.com",
        "password_1": "secret123",
        "password_2": "secret123",
    }
    body.update(overrides)
    return client.post("/api/v1/auth/signup", json=body)


def login(client, user, headers=MOBILE, **body):
    payload = {"username": user.username, "password": user.password, **body}
    return client.post("/api/v1/auth/login", json=payload, headers=headers)


# Signup ------------------------------------------------------------------


def test_signup_creates_user_with_profile_and_zero_counters(client):
    res = signup(client)
    assert res.status_code == 201
    data = res.get_json()["data"]
    assert data["username"] == "newbie" and data["account_status"] == "active"
    assert (
        sql_scalar(
            "SELECT follower_count + following_count + post_count FROM profile "
            "WHERE user_id = :u",
            u=data["id"],
        )
        == 0
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"username": None},
        {"email": None},
        {"password_1": None},
        {"password_2": "other"},
    ],
)
def test_signup_validation(client, overrides):
    assert signup(client, **overrides).status_code == 400


def test_signup_duplicate(client):
    signup(client)
    assert signup(client, email="else@example.com").status_code == 400
    assert signup(client, username="else").status_code == 400


# Login -------------------------------------------------------------------


def test_login_mobile_returns_tokens(client, make_user):
    user = make_user()
    res = login(client, user)
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["user_id"] == user.id
    assert data["access_token"] and data["refresh_token"]


def test_login_web_sets_cookies(client, make_user):
    res = login(client, make_user(), headers={"x-client-type": "web"})
    assert res.status_code == 200
    cookies = res.headers.getlist("Set-Cookie")
    assert any(c.startswith("access-token=") for c in cookies)
    assert any(c.startswith("refresh-token=") for c in cookies)
    assert "access_token" not in res.get_json()["data"]


def test_login_by_email(client, make_user):
    user = make_user()
    res = client.post(
        "/api/v1/auth/login",
        json={"email": f"{user.username}@example.com", "password": user.password},
        headers=MOBILE,
    )
    assert res.status_code == 200


def test_login_errors(client, make_user):
    user = make_user()
    assert login(client, user, password="wrong").status_code == 403
    assert login(client, user, headers={}).status_code == 401  # client type required
    assert client.post("/api/v1/auth/login", json={"password": "x"}).status_code == 400
    assert client.post("/api/v1/auth/login", json={"username": "x"}).status_code == 400
    res = client.post(
        "/api/v1/auth/login",
        json={"username": "ghost", "password": "x"},
        headers=MOBILE,
    )
    assert res.status_code == 404


@pytest.mark.parametrize("status", ["suspended", "banned", "deleted"])
def test_login_blocked_account_status(client, make_user, status):
    assert login(client, make_user(account_status=status)).status_code == 403


# Tokens ------------------------------------------------------------------


def test_current_user_requires_valid_token(client, make_user):
    user = make_user()
    assert client.get("/api/v1/auth/c/user").status_code == 401
    bad = {"Authorization": "Bearer not-a-jwt"}
    assert client.get("/api/v1/auth/c/user", headers=bad).status_code == 401
    res = client.get("/api/v1/auth/c/user", headers=user.headers)
    assert res.status_code == 200
    assert res.get_json()["data"]["user_id"] == user.id


def test_expired_token_is_rejected(client, make_user):
    from settings import Settings
    from utils import generate_jwt_token

    user = make_user()
    token = generate_jwt_token(
        {"id": user.id, "role": 3}, Settings.JWT_ACCESS_TOKEN_HASH_KEY, -5
    )
    res = client.get(
        "/api/v1/auth/c/user", headers={"Authorization": f"Bearer {token}"}
    )
    assert res.status_code == 401
    assert res.get_json()["description"] == "Token expired"


def test_access_token_cookie_is_accepted(client, make_user):
    user = make_user()
    token = user.headers["Authorization"].split(" ")[1]
    client.set_cookie("access-token", token)
    assert client.get("/api/v1/auth/c/user").status_code == 200


def test_unverified_user_is_forbidden(client, make_user):
    res = client.get(
        "/api/v1/auth/c/user", headers=make_user(is_verified=False).headers
    )
    assert res.status_code == 403
    assert res.get_json()["error"] == "AccountNotVerifiedError"


@pytest.mark.parametrize("status", ["suspended", "banned", "deleted"])
def test_blocked_account_tokens_stop_working(client, make_user, status):
    user = make_user(account_status=status)
    assert client.get("/api/v1/auth/c/user", headers=user.headers).status_code == 403


def test_role_without_permission_is_rejected(client, make_user):
    guest = make_user(role=4)  # GUEST has no access to the followings feed
    assert (
        client.get("/api/v1/feed/followings", headers=guest.headers).status_code == 401
    )
    moderator = make_user(role=2)  # follow is USER-only in the registry
    res = client.post(f"/api/v1/users/{guest.id}/follow", headers=moderator.headers)
    assert res.status_code == 401


def test_refresh_rotates_refresh_token(client, make_user):
    user = make_user()
    tokens = login(client, user).get_json()["data"]
    res = client.post(
        "/api/v1/auth/refresh",
        headers={"x-refresh-token": tokens["refresh_token"], **MOBILE},
    )
    assert res.status_code == 200
    new = res.get_json()["data"]
    assert new["refresh_token"] != tokens["refresh_token"]
    # The old refresh token was revoked
    again = client.post(
        "/api/v1/auth/refresh",
        headers={"x-refresh-token": tokens["refresh_token"], **MOBILE},
    )
    assert again.status_code == 401


def test_refresh_errors(client):
    assert client.post("/api/v1/auth/refresh").status_code == 401
    res = client.post("/api/v1/auth/refresh", headers={"x-refresh-token": "junk"})
    assert res.status_code in (401, 500)
    # Signed with the wrong key
    from utils import generate_jwt_token

    forged = generate_jwt_token({"id": 1}, "wrong-key", 5)
    res = client.post("/api/v1/auth/refresh", headers={"x-refresh-token": forged})
    assert res.status_code == 401


def test_logout_revokes_refresh_token(client, make_user):
    user = make_user()
    tokens = login(client, user).get_json()["data"]
    headers = {**user.headers, "refresh-token": tokens["refresh_token"]}
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 200
    res = client.post(
        "/api/v1/auth/refresh",
        headers={"x-refresh-token": tokens["refresh_token"], **MOBILE},
    )
    assert res.status_code == 401
    assert client.post("/api/v1/auth/logout").status_code == 401


def test_logout_all_devices(client, make_user):
    user = make_user()
    t1 = login(client, user).get_json()["data"]
    t2 = login(client, user).get_json()["data"]
    headers = {**user.headers, "refresh-token": t1["refresh_token"]}
    res = client.post("/api/v1/auth/logout?all_device=true", headers=headers)
    assert res.status_code == 200
    assert (
        sql_scalar(
            "SELECT count(*) FROM sessions WHERE user_id = :u AND refresh_token IS NOT NULL",
            u=user.id,
        )
        == 0
    )
    assert t2["refresh_token"]


# OTP ---------------------------------------------------------------------


def test_otp_generate_and_verify(client, make_user, redis_client):
    user = make_user(is_verified=False)
    with patch("repository.auth_repository.send_otp") as send:
        res = client.post("/api/v1/auth/otp/generate", json={"username": user.username})
    assert res.status_code == 200
    otp = send.call_args.args[1]
    assert redis_client.get(f"otp:{user.id}") == otp

    bad = client.post(
        "/api/v1/auth/otp/verify", json={"user_id": user.id, "otp": "000000"}
    )
    assert bad.status_code == 400
    ok = client.post("/api/v1/auth/otp/verify", json={"user_id": user.id, "otp": otp})
    assert ok.status_code == 200
    assert sql_scalar("SELECT is_verified FROM users WHERE id = :u", u=user.id) is True
    # Code is single use; the user is verified now
    again = client.post(
        "/api/v1/auth/otp/verify", json={"user_id": user.id, "otp": otp}
    )
    assert again.status_code == 400


def test_otp_errors(client, make_user):
    assert client.post("/api/v1/auth/otp/generate", json={}).status_code == 400
    assert client.post("/api/v1/auth/otp/verify", json={"otp": "1"}).status_code == 400
    with patch("repository.auth_repository.send_otp"):
        verified = make_user()
        res = client.post(
            "/api/v1/auth/otp/generate", json={"username": verified.username}
        )
        assert res.status_code == 400
        res = client.post("/api/v1/auth/otp/generate", json={"username": "ghost"})
        assert res.status_code == 404
    unverified = make_user(is_verified=False)
    res = client.post(
        "/api/v1/auth/otp/verify", json={"user_id": unverified.id, "otp": "1"}
    )
    assert res.status_code == 400  # expired / never sent


def test_otp_generation_is_rate_limited(client, make_user):
    user = make_user(is_verified=False)
    with patch("repository.auth_repository.send_otp"):
        codes = [
            client.post(
                "/api/v1/auth/otp/generate", json={"user_id": user.id}
            ).status_code
            for _ in range(4)
        ]
    assert codes == [200, 200, 200, 429]


# Password reset ----------------------------------------------------------


def test_password_reset_flow(client, make_user):
    user = make_user()
    with patch("repository.auth_repository.send_password_reset_otp") as send:
        res = client.post(
            "/api/v1/auth/password/forgot", json={"username": user.username}
        )
    assert res.status_code == 200
    code = send.call_args.args[1]

    base = {"username": user.username, "otp": code}
    short = client.post(
        "/api/v1/auth/password/reset",
        json={**base, "password_1": "short", "password_2": "short"},
    )
    assert short.status_code == 400
    mismatch = client.post(
        "/api/v1/auth/password/reset",
        json={**base, "password_1": "longenough1", "password_2": "longenough2"},
    )
    assert mismatch.status_code == 400
    wrong = client.post(
        "/api/v1/auth/password/reset",
        json={
            **base,
            "otp": "999999",
            "password_1": "newpass123",
            "password_2": "newpass123",
        },
    )
    assert wrong.status_code == 400
    ok = client.post(
        "/api/v1/auth/password/reset",
        json={**base, "password_1": "newpass123", "password_2": "newpass123"},
    )
    assert ok.status_code == 200
    assert login(client, user).status_code == 403  # old password gone
    assert login(client, user, password="newpass123").status_code == 200


def test_password_reset_validation(client):
    assert client.post("/api/v1/auth/password/forgot", json={}).status_code == 400
    with patch("repository.auth_repository.send_password_reset_otp"):
        assert (
            client.post(
                "/api/v1/auth/password/forgot", json={"username": "ghost"}
            ).status_code
            == 404
        )
    assert client.post("/api/v1/auth/password/reset", json={}).status_code == 400
    assert (
        client.post("/api/v1/auth/password/reset", json={"username": "x"}).status_code
        == 400
    )


# Rate limiter ------------------------------------------------------------


def test_rate_limiter_blocks_after_limit(client, make_user, monkeypatch, redis_client):
    from settings import Settings

    monkeypatch.setattr(Settings, "RATE_LIMIT_ENABLED", True)
    user = make_user()
    codes = [
        client.get("/api/v1/auth/c/user", headers=user.headers).status_code
        for _ in range(6)
    ]
    assert codes == [200] * 5 + [429]
    key = "rate_limit_endpoint:/api/v1/auth/c/user:127.0.0.1"
    ttl = redis_client.ttl(key)
    assert ttl > 0  # the window always has a TTL (no permanent lockout)
