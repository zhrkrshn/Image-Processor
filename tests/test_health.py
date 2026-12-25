from redis.asyncio import Redis

from app.core.config import get_settings


async def test_liveness(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_readiness_with_dependencies_up(client):
    r = await client.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "checks": {"database": "ok", "broker": "ok"}}


async def test_readiness_reports_broker_down(client, monkeypatch):
    async def fail(self):
        raise ConnectionError

    monkeypatch.setattr(Redis, "ping", fail)
    r = await client.get("/health/ready")
    assert r.status_code == 503
    assert r.json()["checks"]["broker"] == "unavailable"


def test_settings_read_from_env():
    assert get_settings().app_env == "test"
