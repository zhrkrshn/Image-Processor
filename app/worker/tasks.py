import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import PurePath

from sqlalchemy import create_engine, or_, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.db.models import Image, JobStatus, TransformJob
from app.storage import StorageError, get_storage
from app.transforms import TransformError, operations_adapter, run
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

_engine = create_engine(get_settings().sync_database_url, pool_pre_ping=True)
SyncSession = sessionmaker(_engine, expire_on_commit=False)


def enqueue_transform(job_id: uuid.UUID) -> None:
    transform_image.delay(str(job_id))


@celery_app.task(name="transform_image")
def transform_image(job_id: str) -> None:
    run_transform_job(uuid.UUID(job_id))


def _claim(session: Session, job_id: uuid.UUID) -> TransformJob | None:
    """Atomically mark the job running. Returns None if another worker has it or it's done.

    A job left "running" for longer than the stale limit (its worker died) can be claimed
    again, so a redelivered task after a crash still completes.
    """
    now = datetime.now(UTC)
    stale = now - timedelta(seconds=get_settings().job_stale_after_seconds)
    claimed = session.execute(
        update(TransformJob)
        .where(
            TransformJob.id == job_id,
            or_(
                TransformJob.status == JobStatus.QUEUED,
                (TransformJob.status == JobStatus.RUNNING) & (TransformJob.started_at < stale),
            ),
        )
        .values(status=JobStatus.RUNNING, started_at=now)
        .returning(TransformJob.id)
    ).scalar_one_or_none()
    session.commit()
    return session.get(TransformJob, job_id) if claimed else None


def _finish(session: Session, job: TransformJob, status: str, **values) -> None:
    for k, v in values.items():
        setattr(job, k, v)
    job.status = status
    job.finished_at = datetime.now(UTC)
    session.commit()


def run_transform_job(job_id: uuid.UUID) -> None:
    settings = get_settings()
    storage = get_storage()
    with SyncSession() as session:
        job = _claim(session, job_id)
        if job is None:
            logger.info("Job %s is not claimable (already done or running); skipping", job_id)
            return

        source = session.get(Image, job.source_image_id) if job.source_image_id else None
        if source is None:
            _finish(session, job, JobStatus.FAILED, error="The source image was deleted")
            return

        new_key = None
        try:
            ops = operations_adapter.validate_python(job.operations)
            result = run(storage.read(source.storage_key), ops, settings.max_image_pixels)

            image_id = uuid.uuid4()
            new_key = f"{job.owner_id}/{image_id}.{result.extension}"
            storage.save(new_key, result.data, result.content_type)
            image = Image(
                id=image_id,
                owner_id=job.owner_id,
                parent_id=source.id,
                filename=f"{PurePath(source.filename).stem[:240]}-edited.{result.extension}",
                storage_key=new_key,
                format=result.format,
                content_type=result.content_type,
                width=result.width,
                height=result.height,
                size_bytes=len(result.data),
                frame_count=result.frame_count,
            )
            session.add(image)
            session.flush()
            _finish(session, job, JobStatus.SUCCEEDED, result_image_id=image.id, error=None)
        except StorageError:
            logger.exception("Transform job %s: source file missing", job_id)
            session.rollback()
            _finish(session, job, JobStatus.FAILED, error="The source image file is missing")
        except TransformError as exc:
            session.rollback()
            _finish(session, job, JobStatus.FAILED, error=str(exc))
        except Exception:
            logger.exception("Transform job %s failed", job_id)
            session.rollback()
            if new_key:
                storage.delete(new_key)
            _finish(session, job, JobStatus.FAILED, error="Internal error while processing")
