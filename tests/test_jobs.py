"""Transform API and worker: POST /images/{id}/transform, GET /jobs, the Celery task."""

import io
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from PIL import Image
from starlette.concurrency import run_in_threadpool

from app.db.models import JobStatus, TransformJob
from app.storage import get_storage
from app.worker import tasks
from app.worker.tasks import SyncSession, run_transform_job


@pytest.fixture
def queued(monkeypatch):
    """Capture enqueued job IDs instead of sending them to Redis."""
    ids: list[uuid.UUID] = []
    monkeypatch.setattr(tasks, "enqueue_transform", ids.append)
    return ids


async def work(ids):
    """Run the queued jobs as the worker would."""
    while ids:
        await run_in_threadpool(run_transform_job, ids.pop(0))


@pytest.fixture
async def alice(auth_headers):
    return await auth_headers("alice@example.com")


@pytest.fixture
async def image(client, alice, make_image):
    r = await client.post(
        "/images",
        headers=alice,
        files={"file": ("cat.jpg", make_image("JPEG", size=(80, 40)), "image/jpeg")},
    )
    return r.json()


async def transform(client, headers, image_id, *operations):
    return await client.post(
        f"/images/{image_id}/transform", headers=headers, json={"operations": list(operations)}
    )


# --- happy path ---------------------------------------------------------------


async def test_transform_end_to_end(client, alice, image, queued):
    r = await transform(
        client, alice, image["id"], {"op": "resize", "width": 40}, {"op": "format", "to": "png"}
    )
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["status"] == "queued"
    assert job["result_image_id"] is None
    assert r.headers["location"].endswith(f"/jobs/{job['id']}")
    assert queued == [uuid.UUID(job["id"])]

    await work(queued)

    done = (await client.get(f"/jobs/{job['id']}", headers=alice)).json()
    assert done["status"] == "succeeded", done
    assert done["error"] is None
    assert done["started_at"] and done["finished_at"]

    result = (await client.get(f"/images/{done['result_image_id']}", headers=alice)).json()
    assert (result["format"], result["width"], result["height"]) == ("PNG", 40, 20)
    assert result["parent_id"] == image["id"]
    assert result["filename"] == "cat-edited.png"

    content = await client.get(result["content_url"], headers=alice)
    assert content.headers["content-type"] == "image/png"
    assert Image.open(io.BytesIO(content.content)).size == (40, 20)

    # The original is untouched, and both show up in the list.
    original = (await client.get(f"/images/{image['id']}", headers=alice)).json()
    assert original == image
    assert (await client.get("/images", headers=alice)).json()["total"] == 2


async def test_operations_are_stored_as_given(client, alice, image, queued):
    r = await transform(
        client,
        alice,
        image["id"],
        {"op": "filter", "name": "blur"},
        {"op": "watermark", "text": "hi"},
    )
    assert r.json()["operations"] == [
        {"op": "filter", "name": "blur"},
        {
            "op": "watermark",
            "text": "hi",
            "position": "bottom-right",
            "opacity": 0.5,
            "color": "#ffffff",
        },
    ]


async def test_list_jobs(client, alice, image, queued, auth_headers):
    for _ in range(3):
        await transform(client, alice, image["id"], {"op": "flip"})
    bob = await auth_headers("bob@example.com")
    page = (await client.get("/jobs?limit=2", headers=alice)).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    assert (await client.get("/jobs", headers=bob)).json()["total"] == 0


# --- request validation (422, nothing queued) --------------------------------


@pytest.mark.parametrize(
    "operations,match",
    [
        ([{"op": "crop", "x": 70, "y": 0, "width": 20, "height": 10}], "outside the 80x40"),
        ([{"op": "resize", "width": 16000}], "over the limit"),
        ([{"op": "format", "to": "png"}, {"op": "format", "to": "gif"}], "only one format"),
    ],
)
async def test_impossible_operations_are_rejected_up_front(
    client, alice, image, queued, operations, match
):
    r = await transform(client, alice, image["id"], *operations)
    assert r.status_code == 422
    assert match in r.json()["detail"]
    assert queued == []
    assert (await client.get("/jobs", headers=alice)).json()["total"] == 0


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"operations": []},
        {"operations": [{"op": "nope"}]},
        {"operations": [{"op": "rotate"}]},
        {"operations": [{"op": "flip"}] * 21},
    ],
)
async def test_malformed_requests(client, alice, image, queued, body):
    r = await client.post(f"/images/{image['id']}/transform", headers=alice, json=body)
    assert r.status_code == 422
    assert queued == []


# --- access control -----------------------------------------------------------


async def test_cannot_transform_or_see_other_users_work(client, alice, image, queued, auth_headers):
    bob = await auth_headers("bob@example.com")
    assert (await transform(client, bob, image["id"], {"op": "flip"})).status_code == 404
    assert (await transform(client, {}, image["id"], {"op": "flip"})).status_code == 401

    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    assert (await client.get(f"/jobs/{job_id}", headers=bob)).status_code == 404
    assert (await client.get(f"/jobs/{uuid.uuid4()}", headers=alice)).status_code == 404
    assert (await client.get(f"/jobs/{job_id}")).status_code == 401


# --- failures -------------------------------------------------------------------


async def test_queue_unavailable_returns_503_and_marks_job_failed(
    client, alice, image, monkeypatch
):
    def down(job_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr(tasks, "enqueue_transform", down)
    r = await transform(client, alice, image["id"], {"op": "flip"})
    assert r.status_code == 503
    jobs = (await client.get("/jobs", headers=alice)).json()["items"]
    assert [(j["status"], j["error"]) for j in jobs] == [("failed", "The job queue is unavailable")]


async def test_source_deleted_before_job_runs(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    await client.delete(f"/images/{image['id']}", headers=alice)
    await work(queued)
    job = (await client.get(f"/jobs/{job_id}", headers=alice)).json()
    assert (job["status"], job["error"]) == ("failed", "The source image was deleted")


async def test_source_file_missing(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    for f in get_storage().root.rglob(f"{image['id']}.*"):
        f.unlink()
    await work(queued)
    job = (await client.get(f"/jobs/{job_id}", headers=alice)).json()
    assert (job["status"], job["error"]) == ("failed", "The source image file is missing")


async def test_unexpected_error_fails_job_and_leaves_no_files(
    client, alice, image, queued, monkeypatch
):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    files_before = set(get_storage().root.rglob("*.*"))

    storage = get_storage()
    real_save = storage.save

    def save_then_crash(key, data, content_type):
        real_save(key, data, content_type)  # the output file is written...
        raise RuntimeError("disk vanished")  # ...then something unexpected goes wrong

    monkeypatch.setattr(storage, "save", save_then_crash)
    await work(queued)
    monkeypatch.undo()

    job = (await client.get(f"/jobs/{job_id}", headers=alice)).json()
    assert (job["status"], job["error"]) == ("failed", "Internal error while processing")
    assert set(get_storage().root.rglob("*.*")) == files_before
    assert (await client.get("/images", headers=alice)).json()["total"] == 1


# --- delivery semantics ---------------------------------------------------------


async def test_redelivered_job_is_not_processed_twice(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    await run_in_threadpool(run_transform_job, uuid.UUID(job_id))
    await run_in_threadpool(run_transform_job, uuid.UUID(job_id))  # e.g. broker redelivery
    assert (await client.get("/images", headers=alice)).json()["total"] == 2


def _set_running(job_id, started_at):
    with SyncSession() as s:
        job = s.get(TransformJob, uuid.UUID(job_id))
        job.status, job.started_at = JobStatus.RUNNING, started_at
        s.commit()


async def test_running_job_is_left_alone_until_stale(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]

    # Another delivery has it (or its worker died moments ago): don't touch it, but say
    # when to look again, so the task is retried rather than dropped.
    await run_in_threadpool(_set_running, job_id, datetime.now(UTC) - timedelta(seconds=100))
    retry_after = await run_in_threadpool(run_transform_job, uuid.UUID(job_id))
    assert 495 <= retry_after <= 500  # 600s stale limit - 100s already running
    assert (await client.get(f"/jobs/{job_id}", headers=alice)).json()["status"] == "running"

    # That worker died 20 minutes ago: the redelivered task takes over.
    await run_in_threadpool(_set_running, job_id, datetime.now(UTC) - timedelta(minutes=20))
    assert await run_in_threadpool(run_transform_job, uuid.UUID(job_id)) is None
    assert (await client.get(f"/jobs/{job_id}", headers=alice)).json()["status"] == "succeeded"


async def test_task_retries_instead_of_dropping_a_busy_job(client, alice, image, queued):
    """A worker crash redelivers the task at once, while the job still looks "running".
    The task must schedule a retry, or the job would stay "running" forever."""
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    await run_in_threadpool(_set_running, job_id, datetime.now(UTC))
    with pytest.raises(Retry):
        await run_in_threadpool(tasks.transform_image, job_id)


async def test_finished_job_is_not_retried(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    await work(queued)
    await run_in_threadpool(tasks.transform_image, job_id)  # no Retry raised: nothing to do


async def test_time_limit_fails_the_job_cleanly(client, alice, image, queued, monkeypatch):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]

    def too_slow(*args):
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(tasks, "run", too_slow)
    await work(queued)
    job = (await client.get(f"/jobs/{job_id}", headers=alice)).json()
    assert (job["status"], job["error"]) == ("failed", "The transformation took too long")


async def test_deleting_result_keeps_job_history(client, alice, image, queued):
    job_id = (await transform(client, alice, image["id"], {"op": "flip"})).json()["id"]
    await work(queued)
    result_id = (await client.get(f"/jobs/{job_id}", headers=alice)).json()["result_image_id"]
    await client.delete(f"/images/{result_id}", headers=alice)
    job = (await client.get(f"/jobs/{job_id}", headers=alice)).json()
    assert (job["status"], job["result_image_id"]) == ("succeeded", None)


# --- animated GIFs through the API ---------------------------------------------


async def test_animated_gif_frame_count_flows_through(client, alice, queued):
    frames = [Image.new("RGB", (20, 10), c) for c in ("red", "green", "blue")]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50)
    up = (
        await client.post(
            "/images", headers=alice, files={"file": ("a.gif", buf.getvalue(), "image/gif")}
        )
    ).json()
    assert up["frame_count"] == 3

    job_id = (await transform(client, alice, up["id"], {"op": "mirror"})).json()["id"]
    await work(queued)
    result_id = (await client.get(f"/jobs/{job_id}", headers=alice)).json()["result_image_id"]
    result = (await client.get(f"/images/{result_id}", headers=alice)).json()
    assert (result["format"], result["frame_count"]) == ("GIF", 3)
