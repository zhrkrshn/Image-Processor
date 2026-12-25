import os

# Point the app at the test database before any app module reads settings.
os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://imgproc:imgproc@localhost:5432/imgproc_test"
)
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("JWT_SECRET", "test-secret-" + "x" * 32)

import pytest  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from alembic import command  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated_database():
    """Rebuild the test schema from migrations once per run (also tests the migrations)."""
    cfg = Config("alembic.ini")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


@pytest.fixture(autouse=True)
async def clean_tables():
    yield
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    if tables:
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} CASCADE"))


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def register(client):
    async def _register(email="alice@example.com", password="correct-horse-battery"):
        r = await client.post("/auth/register", json={"email": email, "password": password})
        assert r.status_code == 201, r.text
        return r.json()

    return _register


@pytest.fixture
async def login(client):
    async def _login(email="alice@example.com", password="correct-horse-battery"):
        r = await client.post("/auth/login", data={"username": email, "password": password})
        assert r.status_code == 200, r.text
        return r.json()["access_token"]

    return _login
