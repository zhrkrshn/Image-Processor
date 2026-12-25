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

Compose reads these from `.env`: `JWT_SECRET` (required), `APP_ENV`, `POSTGRES_PASSWORD`,
`ACCESS_TOKEN_EXPIRE_MINUTES`, `MAX_UPLOAD_BYTES`, `MAX_IMAGE_PIXELS`, the
`RATE_LIMIT_*_PER_MINUTE` settings, `LOG_LEVEL`, `CORS_ORIGINS` and `FORWARDED_ALLOW_IPS`.
Database, Redis and storage locations are fixed in `docker-compose.yml` to point at the
Compose services. `POSTGRES_PASSWORD` only takes effect when the database volume is first
created; to change it later, change it in Postgres too.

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

Tests need Postgres and Redis running. They use a separate `imgproc_test` database
(rebuilt from the migrations on every run) and Redis database 15.

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run alembic check   # models and migrations agree
```

GitHub Actions (`.github/workflows/ci.yml`) runs the same checks on every pull request and
on pushes to `main`.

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

## Images

All image endpoints need the bearer token. Users only ever see their own images; another
user's image ID returns 404, the same as an ID that doesn't exist.

| Method | Path | Notes |
|---|---|---|
| POST | `/images` | Multipart field `file`. Returns 201 with the image's details. |
| GET | `/images?page=1&limit=20` | The caller's images, newest first. `limit` is 1–100. |
| GET | `/images/{id}` | The image's details. |
| GET | `/images/{id}/content` | The image file itself. |
| DELETE | `/images/{id}` | 204. Removes the image and its file. Images transformed from it are kept. |

```bash
curl -X POST localhost:8000/images -H "Authorization: Bearer $TOKEN" -F file=@photo.jpg
```

**Upload rules**
- Formats: JPEG, PNG, WebP and GIF (multi-picture JPEGs from phone cameras are stored as
  plain JPEG). The format is detected from the file's contents, not its name or the
  declared content type. Anything else returns 415.
- Size: up to `MAX_UPLOAD_BYTES` (10 MiB) and `MAX_IMAGE_PIXELS` (40 megapixels, counting
  every frame of an animation); larger files return 413.

**Metadata is stripped.** Every upload is re-encoded, and EXIF (including GPS location and
camera details), XMP, comments and PNG text chunks are dropped. Before EXIF is dropped,
its orientation is applied to the pixels so photos stay the right way up; the stored
width and height are the upright ones. What's kept: the ICC colour profile, transparency,
and animation frames and timing. JPEGs are re-encoded at quality 95, lossy WebP at 90;
PNG, GIF and lossless WebP stay lossless. Because the stored file is a fresh encode,
`size_bytes` can differ from the uploaded file's size.

**Storage:** files are written under `LOCAL_STORAGE_PATH` as `<user id>/<image id>.<ext>`.
The storage layer is an interface (`app/storage/`), so an S3 backend can be added later
without changing the API code.

## Transformations

A transformation runs in the background and produces a **new image**; the original is
never changed. The new image's `parent_id` points at the source.

| Method | Path | Notes |
|---|---|---|
| POST | `/images/{id}/transform` | Body `{"operations": [...]}`. Returns 202 with the job, and a `Location` header. |
| GET | `/jobs/{id}` | Job status: `queued`, `running`, `succeeded` (see `result_image_id`) or `failed` (see `error`). |
| GET | `/jobs?page=1&limit=20` | The caller's jobs, newest first. |

```bash
curl -X POST localhost:8000/images/$ID/transform -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' -d '{"operations": [
    {"op": "resize", "width": 800},
    {"op": "rotate", "degrees": 90},
    {"op": "filter", "name": "grayscale"},
    {"op": "watermark", "text": "© Me"},
    {"op": "format", "to": "webp"},
    {"op": "compress", "quality": 80}
  ]}'
curl localhost:8000/jobs/$JOB_ID -H "Authorization: Bearer $TOKEN"
```

Operations run in the order given (up to 20 per request):

| `op` | Fields | |
|---|---|---|
| `resize` | `width`, `height` (either or both), `fit`: `contain` (default), `cover`, `fill` | One dimension keeps the aspect ratio. With both: `contain` fits inside the box, `cover` fills it and crops the overflow, `fill` stretches. |
| `crop` | `x`, `y`, `width`, `height` | Pixels, measured on the image as it is at that point in the list. |
| `rotate` | `degrees` (−360 to 360, clockwise), `expand` (default true), `background` | Uncovered corners are transparent, or white for JPEG output, unless `background` (any CSS colour) is given. |
| `watermark` | `text`, `position` (`top-left`, `top-right`, `bottom-left`, `bottom-right` (default), `center`), `opacity` (0–1, default 0.5), `color` (default white), `size` (px, default 5% of width) | |
| `flip` | — | Upside down (top ↔ bottom). |
| `mirror` | — | Left ↔ right. |
| `compress` | `quality` (1–100) | JPEG and WebP quality. For PNG and GIF, which are lossless, it selects the strongest lossless compression. At most one per request. |
| `format` | `to`: `jpeg`, `png`, `webp`, `gif` | At most one per request. Transparency is flattened onto white for JPEG. |
| `filter` | `name`: `grayscale`, `sepia`, `blur`, `sharpen`, `invert`; `radius` (blur only, default 2) | |

**Checked before queuing:** the request is validated against the source image's size, so a
crop outside the image, or a result over `MAX_IMAGE_PIXELS` or 16,384px per side, returns
422 straight away instead of a failed job.

**Animated GIF, WebP and PNG:** every frame is transformed and the timing is kept. With
`format: jpeg` only the first frame is used.

**Defaults:** without `compress`, JPEG and WebP results are saved at quality 90.

**Reliability:** job state lives in Postgres. A job is acknowledged only after it finishes.
If a worker dies mid-job, Celery redelivers the task; it sees the job still "running" and
retries once the job has been running longer than `JOB_STALE_AFTER_SECONDS` (600), then
takes it over and completes it. A job that runs past `JOB_TIME_LIMIT_SECONDS` (300) fails
with "The transformation took too long" (and is killed 30 seconds later if it doesn't
stop). If Redis is down, `POST .../transform` returns 503.

## Errors

Errors are JSON with a `detail` field, using FastAPI's standard shape:

| Status | When |
|---|---|
| 401 | Missing, invalid or expired token; wrong login (with `WWW-Authenticate: Bearer`). |
| 404 | Not found, or belongs to another user. |
| 409 | Email already registered. |
| 413 | Request body, file or resulting image too large. |
| 415 | Upload isn't a supported image. |
| 422 | Invalid input. Field errors are a list in `detail`; impossible transformations are a message. |
| 429 | Rate limit hit; see `Retry-After` (seconds). |
| 500 | Unexpected error: `{"detail": "Internal server error", "request_id": "..."}`. Details go to the logs only. |
| 503 | Redis unavailable when submitting a transform. |

Every response carries an `X-Request-ID` header, which also appears on every log line for
that request. Send your own `X-Request-ID` (up to 64 letters, digits, `.`, `_`, `-`) to
trace a request across services.

## Rate limits

Counted per minute in Redis. Set any limit to `0` to turn it off.

| Setting | Default | Counted per |
|---|---|---|
| `RATE_LIMIT_AUTH_PER_MINUTE` | 10 | Client IP for register and login, and also per account (email) for login |
| `RATE_LIMIT_UPLOAD_PER_MINUTE` | 30 | User |
| `RATE_LIMIT_TRANSFORM_PER_MINUTE` | 60 | User |

If Redis is unreachable, requests are allowed rather than refused, and a warning is logged.

## Health

- `GET /health`: liveness.
- `GET /health/ready`: checks the database and Redis; returns 503 if either is down. The
  Docker Compose `api` service uses it as its healthcheck.

## Configuration

All settings are environment variables (or `.env`); see `.env.example`.

| Variable | Default | |
|---|---|---|
| `APP_ENV` | `development` | `production` enforces a strong `JWT_SECRET` and hides the docs. |
| `DATABASE_URL` | local Postgres | Async SQLAlchemy URL (`postgresql+asyncpg://...`). The worker derives its sync URL from it. |
| `REDIS_URL` | `redis://localhost:6379/0` | Job queue and rate-limit counters. |
| `JWT_SECRET` | `change-me` | Required, 32+ characters in production. |
| `JWT_ALGORITHM` | `HS256` | `HS256`, `HS384` or `HS512`. |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | 60 | |
| `STORAGE_BACKEND` | `local` | Only `local` for now. |
| `LOCAL_STORAGE_PATH` | `./storage` | Shared by the API and the worker. |
| `MAX_UPLOAD_BYTES` | 10485760 | 10 MiB. Request bodies over this plus 64 KiB are refused with 413. |
| `MAX_IMAGE_PIXELS` | 40000000 | Per image, counting every animation frame. |
| `JOB_STALE_AFTER_SECONDS` | 600 | When a "running" job whose worker died is picked up again. |
| `JOB_TIME_LIMIT_SECONDS` | 300 | Hard limit per transform job. |
| `RATE_LIMIT_*_PER_MINUTE` | see above | |
| `LOG_LEVEL` | `INFO` | |
| `CORS_ORIGINS` | `[]` | JSON list of browser origins allowed to call the API, e.g. `["https://app.example.com"]`. |
| `DOCS_ENABLED` | on, off in production | `/docs`, `/redoc` and `/openapi.json`. |

## Deploying to production

Things to set up yourself:

1. **Secrets:** in `.env`, set `JWT_SECRET`
   (`python -c "import secrets; print(secrets.token_urlsafe(64))"`), `APP_ENV=production`
   and a strong `POSTGRES_PASSWORD` (letters and digits, set before the first start; see above).
2. **Reverse proxy with HTTPS** (nginx, Caddy, a cloud load balancer). Tokens are bearer
   credentials, so serve the API over HTTPS only.
   - Set its body limit to match, e.g. nginx `client_max_body_size 11m;`, so huge uploads are
     refused before they reach the app.
   - Rate limits use the client IP. The Compose command runs uvicorn with `--proxy-headers`;
     set `FORWARDED_ALLOW_IPS` in `.env` to your proxy's address so `X-Forwarded-For` is
     trusted from it (and only from it). Without it, every request appears to come from
     the proxy and all users share one rate-limit bucket.
3. **Persistent storage:** the API and worker must share `LOCAL_STORAGE_PATH` (the Compose
   `storage` volume does this on one host). Back it up along with Postgres. Running on several
   hosts needs shared storage; an S3 backend can be added behind `app/storage/`, at which
   point you'd need an S3 bucket and credentials.
4. **Workers:** scale with `docker compose up --scale worker=N`. Each worker processes one job
   at a time per process.
5. **CORS:** set `CORS_ORIGINS` if a browser front-end on another origin calls the API.

## Project layout

```
app/
  main.py            app factory, middleware, error handler
  middleware.py      request IDs, body-size limit
  api/               routes: auth, images, transforms/jobs, health
  core/              settings, JWT/passwords, rate limiting, logging
  db/                models and async session
  imaging.py         upload validation and metadata stripping
  transforms.py      the nine operations: validation, planning, Pillow pipeline
  storage/           storage interface and local-disk backend
  worker/            Celery app and the transform task
alembic/             database migrations
tests/               pytest suite (real Postgres and Redis)
```
