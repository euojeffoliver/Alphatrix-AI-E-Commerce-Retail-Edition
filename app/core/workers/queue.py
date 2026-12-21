"""Filas persistentes de jobs (Redis em producao + fallback inline em desenvolvimento/testes)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import socket
import uuid
from typing import Any, Protocol

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.storage.base import ObjectStorage
from app.core.workers.tasks import execute_job_by_id
from app.database.base import utc_now
from app.database.models import AIJob
from app.exceptions import ConfigurationError, ResourceNotFoundError

logger = logging.getLogger(__name__)

AI_JOBS_QUEUE_KEY = "alphatrix:jobs:ai_pipeline"
WORKER_HEARTBEAT_KEY = "alphatrix:worker:heartbeat"


def serialize_ai_job(job: AIJob) -> dict[str, Any]:
    """Serializa AIJob para respostas HTTP e logs."""
    return {
        "job_id": job.id,
        "job_type": job.job_type,
        "status": job.status,
        "product_id": job.product_id,
        "version_id": job.version_id,
        "attempts": job.attempts,
        "error_message": job.error_message,
        "result": job.result_json,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }


def publish_worker_heartbeat(redis_client: Any, *, ttl_seconds: int = 60) -> dict[str, Any]:
    """Registra pulso de vida do processo worker no Redis para o endpoint /health."""
    payload = {
        "alive": True,
        "hostname": socket.gethostname(),
        "updated_at": utc_now().isoformat(),
    }
    if redis_client is not None:
        try:
            redis_client.setex(WORKER_HEARTBEAT_KEY, max(10, int(ttl_seconds)), json.dumps(payload))
        except Exception as exc:
            logger.warning("Could not publish worker heartbeat: %s", exc)
    return payload


def read_worker_heartbeat(redis_client: Any) -> dict[str, Any] | None:
    """Consulta o ultimo heartbeat publicado pelo worker no Redis."""
    if redis_client is None:
        return None
    try:
        raw = redis_client.get(WORKER_HEARTBEAT_KEY)
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        return json.loads(raw)
    except Exception:
        return None


def get_job_status(db: Session, job_id: str) -> dict[str, Any]:
    """Busca estado atual de um AIJob pelo identificador."""
    job = db.get(AIJob, job_id)
    if job is None:
        raise ResourceNotFoundError(f"Job '{job_id}' não encontrado.")
    return serialize_ai_job(job)


def list_recent_jobs(db: Session, *, product_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Lista jobs recentes para monitoramento administrativo."""
    stmt = select(AIJob).order_by(desc(AIJob.created_at)).limit(max(1, min(100, limit)))
    if product_id is not None:
        stmt = select(AIJob).where(AIJob.product_id == product_id).order_by(desc(AIJob.created_at)).limit(limit)
    return [serialize_ai_job(j) for j in db.scalars(stmt).all()]


class JobQueue(Protocol):
    """Contrato para enfileiramento de tarefas assincronas de IA."""

    mode_name: str

    def enqueue_ai_pipeline(
        self,
        db: Session,
        *,
        product_id: int,
        payload: dict[str, Any],
        requested_by_user_id: int | None = None,
        storage: ObjectStorage,
    ) -> dict[str, Any]: ...


class RedisJobQueue:
    """Enfileira job persistido em SQL para processamento assincrono no worker Redis."""

    mode_name = "redis"

    def __init__(self, redis_client: Any, settings: Settings | None = None) -> None:
        if redis_client is None:
            raise ConfigurationError("Redis client is required for RedisJobQueue.")
        self.redis = redis_client
        self.settings = settings or get_settings()

    def enqueue_ai_pipeline(
        self,
        db: Session,
        *,
        product_id: int,
        payload: dict[str, Any],
        requested_by_user_id: int | None = None,
        storage: ObjectStorage,  # noqa: ARG002 - processado pelo worker remoto via Storage compartilhado
    ) -> dict[str, Any]:
        job = AIJob(
            id=f"job_{uuid.uuid4().hex[:16]}",
            job_type="ai_product_pipeline",
            status="QUEUED",
            product_id=product_id,
            requested_by_user_id=requested_by_user_id,
            payload_json={**payload, "product_id": product_id},
        )
        db.add(job)
        db.commit()
        db.refresh(job)
        try:
            self.redis.lpush(AI_JOBS_QUEUE_KEY, job.id)
        except Exception as exc:
            logger.warning("Falha ao enfileirar AIJob %s no Redis (permanece QUEUED para reconciliacao): %s", job.id, exc)
            job.error_message = f"Aguardando reconciliacao da fila Redis: {str(exc)[:180]}"
            db.commit()
            db.refresh(job)
        return {"mode": self.mode_name, **serialize_ai_job(job)}


def reconcile_queued_ai_jobs(
    db: Session,
    *,
    redis_client: Any,
    stale_after_seconds: int = 30,
    max_batch: int = 20,
) -> int:
    """Reenfileira AIJobs QUEUED que nao entraram no Redis e recupera travados."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    queued_jobs = list(
        db.scalars(
            select(AIJob)
            .where(AIJob.status == "QUEUED")
            .order_by(AIJob.created_at.asc())
            .limit(max_batch)
        ).all()
    )
    requeued = 0
    for job in queued_jobs:
        created = (
            job.created_at.replace(tzinfo=timezone.utc)
            if job.created_at.tzinfo is None
            else job.created_at.astimezone(timezone.utc)
        )
        if created <= cutoff:
            try:
                redis_client.lpush(AI_JOBS_QUEUE_KEY, job.id)
                requeued += 1
            except Exception as exc:
                logger.warning("Falha ao reenfileirar AIJob %s na reconciliacao: %s", job.id, exc)
    return requeued


class InlineJobQueue:
    """Fallback seguro de desenvolvimento/teste que persiste o AIJob e executa inline."""

    mode_name = "inline"

    def __init__(self, settings: Settings | None = None, **task_overrides: Any) -> None:
        self.settings = settings or get_settings()
        self.task_overrides = task_overrides

    def enqueue_ai_pipeline(
        self,
        db: Session,
        *,
        product_id: int,
        payload: dict[str, Any],
        requested_by_user_id: int | None = None,
        storage: ObjectStorage,
    ) -> dict[str, Any]:
        job = AIJob(
            id=f"job_{uuid.uuid4().hex[:16]}",
            job_type="ai_product_pipeline",
            status="QUEUED",
            product_id=product_id,
            requested_by_user_id=requested_by_user_id,
            payload_json={**payload, "product_id": product_id},
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        res = execute_job_by_id(
            db,
            job.id,
            storage=storage,
            settings=self.settings,
            raise_on_error=True,
            **self.task_overrides,
        )
        return {"mode": self.mode_name, **res}


def build_job_queue(
    settings: Settings | None = None,
    *,
    redis_client: Any | None = None,
    force_inline: bool = False,
) -> JobQueue:
    """Seleciona RedisJobQueue ou InlineJobQueue conforme modo e disponibilidade de worker."""
    cfg = settings or get_settings()
    if force_inline or cfg.worker_mode == "inline":
        return InlineJobQueue(settings=cfg)

    if cfg.worker_mode == "redis":
        if redis_client is None:
            raise ConfigurationError(
                "WORKER_MODE=redis exige REDIS_URL configurado e cliente Redis ativo."
            )
        return RedisJobQueue(redis_client=redis_client, settings=cfg)

    # WORKER_MODE=auto: usa Redis quando worker ativo esta respondendo ou fallback inline esta desligado
    if redis_client is not None:
        if read_worker_heartbeat(redis_client) is not None or not cfg.worker_inline_fallback:
            return RedisJobQueue(redis_client=redis_client, settings=cfg)
    return InlineJobQueue(settings=cfg)
