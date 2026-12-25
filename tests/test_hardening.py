"""Request IDs, error responses, body-size limit, rate limits, CORS and docs settings."""

import logging

import pytest
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core import ratelimit
from app.core.config import Settings, get_settings
from app.main import app as main_app
from app.main import create_app

# --- request IDs ------------------------------------------------------------------


async def test_every_response_has_a_request_id(client):
    r = await client.get("/health")
    assert len(r.headers["x-request-id"]) == 32


async def test_incoming_request_id_is_kept_if_sane(client):
    r = await client.get("/health", headers={"X-Request-ID": "abc-123.DEF_4"})
    assert r.headers["x-request-id"] == "abc-123.DEF_4"
    r = await client.get("/health", headers={"X-Request-ID": "bad id\nwith newline"})
    assert r.headers["x-request-id"] != "bad id\nwith newline"
    assert len(r.headers["x-request-id"]) == 32


# --- unhandled errors ----------------------------------------------------------------


async def test_unhandled_error_is_generic_json_with_request_id(caplog):
    app = create_app()
    boom = APIRouter()

    @boom.get("/boom")
    async def _boom():
        raise RuntimeError("secret internal detail")

    app.include_router(boom)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        with caplog.at_level(logging.ERROR):
            r = await c.get("/boom", headers={"X-Request-ID": "trace-me"})
    assert r.status_code == 500
    assert r.json() == {"detail": "Internal server error", "request_id": "trace-me"}
    assert "secret" not in r.text
    assert r.headers["x-request-id"] == "trace-me"
    assert "secret internal detail" in caplog.text  # but it is logged for operators


# --- body size limit -----------------------------------------------------------------


async def test_oversized_body_rejected_from_content_length(client, auth_headers, monkeypatch):
    headers = await auth_headers()
    limit = get_settings().max_request_bytes
    r = await client.post(
        "/images", headers=headers, files={"file": ("big.png", b"x" * (limit + 1), "image/png")}
    )
    assert r.status_code == 413
    assert "larger than" in r.json()["detail"]


async def test_oversized_chunked_body_rejected_while_streaming(client, auth_headers):
    headers = await auth_headers()
    limit = get_settings().max_request_bytes

    async def chunks():
        yield (
            b'--x\r\nContent-Disposition: form-data; name="file"; filename="a.png"\r\n'
            b"Content-Type: image/png\r\n\r\n"
        )
        for _ in range(limit // 65536 + 2):
            yield b"x" * 65536

    # A generator body is sent without Content-Length (chunked), so the limit must be
    # enforced by counting bytes as they arrive.
    r = await client.post(
        "/images",
        headers={**headers, "Content-Type": "multipart/form-data; boundary=x"},
        content=chunks(),
    )
    assert r.status_code == 413


async def test_normal_requests_unaffected(client, register):
    await register()  # small JSON body passes straight through


# --- rate limits ---------------------------------------------------------------------


async def test_login_is_rate_limited_per_ip(client, register, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_auth_per_minute", 3)
    await register()
    for i in range(3):
        r = await client.post("/auth/login", data={"username": f"u{i}@x.com", "password": "nope"})
        assert r.status_code == 401
    r = await client.post("/auth/login", data={"username": "u9@x.com", "password": "nope"})
    assert r.status_code == 429
    assert 1 <= int(r.headers["retry-after"]) <= 60


async def test_login_is_rate_limited_per_account(client, register, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_auth_per_minute", 3)
    await register()

    def attempt(ip):
        transport = ASGITransport(app=main_app, client=(ip, 1234))
        return AsyncClient(transport=transport, base_url="http://test")

    for i in range(3):  # three different IPs, same account
        async with attempt(f"10.0.0.{i}") as c:
            r = await c.post(
                "/auth/login", data={"username": "alice@example.com", "password": "wrong"}
            )
            assert r.status_code == 401
    async with attempt("10.0.0.99") as c:
        r = await c.post("/auth/login", data={"username": "ALICE@example.com", "password": "x"})
        assert r.status_code == 429


async def test_register_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_auth_per_minute", 2)
    codes = []
    for i in range(3):
        r = await client.post(
            "/auth/register", json={"email": f"n{i}@example.com", "password": "long-password"}
        )
        codes.append(r.status_code)
    assert codes == [201, 201, 429]


async def test_upload_and_transform_limits_are_per_user(
    client, auth_headers, make_image, monkeypatch
):
    monkeypatch.setattr(get_settings(), "rate_limit_upload_per_minute", 1)
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    files = {"file": ("a.png", make_image(), "image/png")}
    assert (await client.post("/images", headers=alice, files=files)).status_code == 201
    assert (await client.post("/images", headers=alice, files=files)).status_code == 429
    assert (await client.post("/images", headers=bob, files=files)).status_code == 201

    monkeypatch.setattr(get_settings(), "rate_limit_transform_per_minute", 1)
    from app.worker import tasks

    monkeypatch.setattr(tasks, "enqueue_transform", lambda job_id: None)
    image_id = (await client.get("/images", headers=alice)).json()["items"][0]["id"]
    body = {"operations": [{"op": "flip"}]}
    url = f"/images/{image_id}/transform"
    assert (await client.post(url, headers=alice, json=body)).status_code == 202
    assert (await client.post(url, headers=alice, json=body)).status_code == 429


async def test_zero_disables_a_limit(client, register, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_auth_per_minute", 0)
    for _ in range(15):
        r = await client.post("/auth/login", data={"username": "a@b.com", "password": "x"})
        assert r.status_code == 401


async def test_redis_outage_fails_open(client, register, monkeypatch, caplog):
    await register()

    def broken_pipeline(*a, **kw):
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(ratelimit.get_redis(), "pipeline", broken_pipeline)
    r = await client.post(
        "/auth/login", data={"username": "alice@example.com", "password": "correct-horse-battery"}
    )
    assert r.status_code == 200
    assert "Rate limiter unavailable" in caplog.text


# --- settings-driven behaviour ----------------------------------------------------


@pytest.mark.parametrize(
    "env,docs_enabled,expected",
    [
        ("development", None, True),
        ("production", None, False),
        ("production", True, True),
        ("development", False, False),
    ],
)
def test_docs_toggle(env, docs_enabled, expected):
    s = Settings(app_env=env, docs_enabled=docs_enabled, jwt_secret="x" * 40)
    assert s.show_docs is expected


async def test_docs_hidden_when_disabled(monkeypatch):
    monkeypatch.setattr(get_settings(), "docs_enabled", False)
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404


async def test_cors_only_for_configured_origins(monkeypatch):
    monkeypatch.setattr(get_settings(), "cors_origins", ["https://app.example.com"])
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        preflight = {"Access-Control-Request-Method": "POST"}
        ok = await c.options("/images", headers={"Origin": "https://app.example.com", **preflight})
        bad = await c.options("/images", headers={"Origin": "https://evil.example", **preflight})
    assert ok.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-origin" not in bad.headers


async def test_no_cors_headers_by_default(client):
    r = await client.get("/health", headers={"Origin": "https://anywhere.example"})
    assert "access-control-allow-origin" not in r.headers
