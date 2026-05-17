import ssl

from celery import Celery

from src.config import settings

celery_app = Celery(
    "rag_platform",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["src.ingestion.tasks"],
)

_ssl_opts = (
    {"ssl_cert_reqs": ssl.CERT_NONE, "ssl_check_hostname": False}
    if settings.redis_url.startswith("rediss://")
    else {}
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_routes={
        "src.ingestion.tasks.ingest_document": {"queue": "ingestion"},
    },
    task_default_queue="ingestion",
    broker_use_ssl=_ssl_opts or None,
    redis_backend_use_ssl=_ssl_opts or None,
)
