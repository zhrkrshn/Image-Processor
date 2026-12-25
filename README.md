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

## Authentication

| Method | Path | Body | Returns |
|---|---|---|---|
| POST | `/auth/register` | JSON `{"email", "password"}` (8–128 chars) | 201 user, 409 if the email is taken |
| POST | `/auth/login` | form fields `username` (the email) and `password` | `{"access_token", "token_type", "expires_in"}` |
| GET | `/auth/me` | — | the current user |

Send the token as `Authorization: Bearer <token>`. Login uses the OAuth2 password form,
so the **Authorize** button in `/docs` works. Emails are case-insensitive. Passwords are
hashed with Argon2id. Tokens are HS256 JWTs that expire after
`ACCESS_TOKEN_EXPIRE_MINUTES` (default 60). With `APP_ENV=production`, the app refuses to
start unless `JWT_SECRET` is at least 32 characters.

```bash
curl -X POST localhost:8000/auth/register -H 'content-type: application/json' \
  -d '{"email":"me@example.com","password":"a-long-password"}'
curl -X POST localhost:8000/auth/login -d 'username=me@example.com&password=a-long-password'
```

## Health

- `GET /health`: liveness.
- `GET /health/ready`: checks the database and Redis; returns 503 if either is down.
