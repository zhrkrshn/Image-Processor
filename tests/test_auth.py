import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import Settings, get_settings
from app.core.security import create_access_token


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- register ---------------------------------------------------------------


async def test_register_returns_user_without_password(register):
    user = await register()
    assert user["email"] == "alice@example.com"
    assert uuid.UUID(user["id"])
    assert "password" not in user and "password_hash" not in user


async def test_register_lowercases_email(register):
    user = await register(email="Alice@Example.COM")
    assert user["email"] == "alice@example.com"


async def test_register_duplicate_email_is_case_insensitive(client, register):
    await register()
    r = await client.post(
        "/auth/register", json={"email": "ALICE@example.com", "password": "another-password"}
    )
    assert r.status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"email": "not-an-email", "password": "long-enough-pw"},
        {"email": "bob@example.com", "password": "short"},
        {"email": "bob@example.com", "password": "x" * 129},
        {"email": "bob@example.com"},
    ],
)
async def test_register_rejects_invalid_input(client, body):
    r = await client.post("/auth/register", json=body)
    assert r.status_code == 422


# --- login ------------------------------------------------------------------


async def test_login_returns_bearer_token(client, register):
    await register()
    r = await client.post(
        "/auth/login", data={"username": "alice@example.com", "password": "correct-horse-battery"}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == get_settings().access_token_expire_minutes * 60
    assert body["access_token"]


async def test_login_email_is_case_insensitive(register, login):
    await register()
    assert await login(email="ALICE@EXAMPLE.com")


@pytest.mark.parametrize(
    "username,password",
    [("alice@example.com", "wrong-password"), ("nobody@example.com", "correct-horse-battery")],
)
async def test_login_failures_are_indistinguishable(client, register, username, password):
    await register()
    r = await client.post("/auth/login", data={"username": username, "password": password})
    assert r.status_code == 401
    assert r.json() == {"detail": "Incorrect email or password"}


async def test_overlong_login_password_is_rejected_without_hashing(client, register, monkeypatch):
    await register()

    def must_not_hash(*args):
        raise AssertionError("verify_password should not run")

    monkeypatch.setattr("app.api.auth.verify_password", must_not_hash)
    r = await client.post(
        "/auth/login", data={"username": "alice@example.com", "password": "x" * 100_000}
    )
    assert r.status_code == 401
    assert r.json() == {"detail": "Incorrect email or password"}


# --- protected endpoint -----------------------------------------------------


async def test_me_with_valid_token(client, register, login):
    user = await register()
    r = await client.get("/auth/me", headers=bearer(await login()))
    assert r.status_code == 200
    assert r.json()["id"] == user["id"]


async def test_me_without_token(client):
    r = await client.get("/auth/me")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def _forge(claims: dict, secret: str | None = None, alg: str = "HS256") -> str:
    return jwt.encode(claims, secret or get_settings().jwt_secret, algorithm=alg)


async def test_me_rejects_bad_tokens(client, register):
    user_id = (await register())["id"]
    now = datetime.now(UTC)
    valid = {"sub": user_id, "iat": now, "exp": now + timedelta(minutes=5), "type": "access"}
    bad_tokens = {
        "garbage": "not.a.jwt",
        "wrong secret": _forge(valid, secret="some-other-secret-" + "y" * 32),
        "expired": _forge({**valid, "exp": now - timedelta(seconds=1)}),
        "wrong type": _forge({**valid, "type": "refresh"}),
        "missing exp": _forge({k: v for k, v in valid.items() if k != "exp"}),
        "non-uuid sub": _forge({**valid, "sub": "admin"}),
        "alg none": jwt.encode(valid, None, algorithm="none"),
    }
    for name, token in bad_tokens.items():
        r = await client.get("/auth/me", headers=bearer(token))
        assert r.status_code == 401, name


async def test_token_for_deleted_user_is_rejected(client):
    token, _ = create_access_token(uuid.uuid4())
    r = await client.get("/auth/me", headers=bearer(token))
    assert r.status_code == 401


# --- settings ---------------------------------------------------------------


def test_production_requires_strong_secret():
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(app_env="production", jwt_secret="change-me")
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(app_env="production", jwt_secret="too-short")
    Settings(app_env="production", jwt_secret="x" * 32)
