from celery import Celery

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery("image_processor", broker=settings.redis_url, include=["app.worker.tasks"])
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    # Ack only after the task finishes, and re-queue it if the worker process dies,
    # so a crash mid-transform doesn't lose the job.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    # The soft limit raises inside the task so the job is marked failed cleanly; the hard
    # limit (30s later) kills a task stuck in C code.
    task_soft_time_limit=settings.job_time_limit_seconds,
    task_time_limit=settings.job_time_limit_seconds + 30,
    task_ignore_result=True,  # job state lives in Postgres, not in Celery
    broker_connection_retry_on_startup=True,
)
