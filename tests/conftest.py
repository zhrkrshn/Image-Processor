import os

# Point the app at the test database before any app module reads settings.
os.environ.setdefault(
    "DATABASE_URL", "postgresql+asyncpg://imgproc:imgproc@localhost:5432/imgproc_test"
)
os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("JWT_SECRET", "test-secret")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
