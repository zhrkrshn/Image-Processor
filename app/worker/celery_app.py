from celery import Celery

from app.core.config import get_settings

settings = get_settings()

celery_app = Celery("image_processor", broker=settings.redis_url, include=[])
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_connection_retry_on_startup=True,
)
