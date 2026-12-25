# Image Processor

An API for uploading images and transforming them (resize, crop, rotate, watermark,
flip, mirror, compress, change format, apply filters). Authenticated with JWT.

**Stack:** FastAPI · PostgreSQL (async SQLAlchemy + Alembic) · Celery + Redis · Pillow.

## Run with Docker

```bash
cp .env.example .env   # then set JWT_SECRET
docker compose up --build
```

The API is at http://localhost:8000 and interactive docs at http://localhost:8000/docs.
Migrations run automatically when the `api` container starts.

## Run locally without Docker

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), PostgreSQL and Redis running locally.

```bash
uv sync
cp .env.example .env
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
uv run celery -A app.worker.celery_app worker --loglevel=info   # separate terminal
```

## Tests

Tests use a separate `imgproc_test` database and need Postgres and Redis running.

```bash
uv run pytest
uv run ruff check .
```

## Health

- `GET /health`: liveness.
- `GET /health/ready`: checks the database and Redis; returns 503 if either is down.
