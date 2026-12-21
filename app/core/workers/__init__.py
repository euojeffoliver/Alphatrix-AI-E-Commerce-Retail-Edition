"""Fila assincrona Redis e worker loop modular para jobs de IA e catalogo."""

from app.core.workers.queue import (
    AI_JOBS_QUEUE_KEY,
    WORKER_HEARTBEAT_KEY,
    InlineJobQueue,
    JobQueue,
    RedisJobQueue,
    build_job_queue,
    get_job_status,
    list_recent_jobs,
    publish_worker_heartbeat,
    read_worker_heartbeat,
    serialize_ai_job,
)
from app.core.workers.tasks import execute_job_by_id

__all__ = [
    "AI_JOBS_QUEUE_KEY",
    "WORKER_HEARTBEAT_KEY",
    "InlineJobQueue",
    "JobQueue",
    "RedisJobQueue",
    "build_job_queue",
    "execute_job_by_id",
    "get_job_status",
    "list_recent_jobs",
    "publish_worker_heartbeat",
    "read_worker_heartbeat",
    "serialize_ai_job",
]
