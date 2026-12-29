"""Tarefas de IA feitas em segundo plano."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.storage.base import ObjectStorage
from app.database.base import utc_now
from app.database.models import AIJob, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.logging_config import redact_sensitive_text
from app.services.ai_product_pipeline import run_ai_product_pipeline

logger = logging.getLogger(__name__)


def _serialize_basic(job: AIJob) -> dict[str, Any]:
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


# Resumo que vai para a tela. O codigo de aprovacao fica de fora: so chega pelo WhatsApp
_RESULT_FIELDS = (
    "product_id",
    "sku",
    "version_id",
    "version_number",
    "workflow_status",
    "official_price",
    "commercial_title",
    "commercial_description",
    "original_image_url",
    "ai_image_url",
    "approval_id",
    "code_hint",
    "expires_at",
    "whatsapp_dispatch",
)


def _get_job(db: Session, job_id: str) -> AIJob:
    job = db.get(AIJob, job_id)
    if job is None:
        raise ResourceNotFoundError(f"AIJob '{job_id}' não encontrado.")
    return job


def _claim_job(db: Session, job_id: str) -> bool:
    """Pega o trabalho para si. Com dois workers, so um consegue."""
    claimed = db.execute(
        update(AIJob)
        .where(AIJob.id == job_id, AIJob.status.in_(("QUEUED", "FAILED")))
        .values(
            status="PROCESSING",
            attempts=func.coalesce(AIJob.attempts, 0) + 1,
            started_at=utc_now(),
            error_message=None,
        )
    )
    db.commit()
    db.expire_all()
    return claimed.rowcount == 1


def _run_job(db: Session, job: AIJob, **services: Any) -> dict[str, Any]:
    if job.job_type != "ai_product_pipeline":
        raise DomainValidationError(f"Tipo de job desconhecido: {job.job_type}")
    payload = dict(job.payload_json or {})
    return run_ai_product_pipeline(
        db,
        product_id=int(job.product_id or payload.get("product_id") or 0),
        actor_user=db.get(User, job.requested_by_user_id) if job.requested_by_user_id else None,
        style_hint=str(payload.get("style_hint") or "clean_studio"),
        instructions=payload.get("instructions"),
        apply_generated_title=bool(payload.get("apply_generated_title", True)),
        approver_phone_e164=payload.get("approver_phone_e164"),
        source_channel=str(payload.get("source_channel") or "worker"),
        **services,
    )


def execute_job_by_id(
    db: Session,
    job_id: str,
    *,
    storage: ObjectStorage,
    settings: Settings | None = None,
    raise_on_error: bool = False,
    vision_provider: Any | None = None,
    copy_provider: Any | None = None,
    image_provider: Any | None = None,
    whatsapp_sender: Any | None = None,
) -> dict[str, Any]:
    """Executa um trabalho da fila e grava se deu certo ou nao."""
    job = _get_job(db, job_id)
    if job.status in {"CANCELLED", "COMPLETED"}:
        return _serialize_basic(job)
    claimed = _claim_job(db, job_id)
    job = _get_job(db, job_id)
    if not claimed:
        return _serialize_basic(job)

    try:
        res = _run_job(
            db,
            job,
            storage=storage,
            settings=settings or get_settings(),
            vision_provider=vision_provider,
            copy_provider=copy_provider,
            image_provider=image_provider,
            whatsapp_sender=whatsapp_sender,
        )
        job = db.get(AIJob, job_id)
        assert job is not None
        job.status = "COMPLETED"
        job.version_id = int(res["version_id"])
        job.result_json = {field: res[field] for field in _RESULT_FIELDS}
        job.finished_at = utc_now()
        db.commit()
        db.refresh(job)
        return _serialize_basic(job)
    except Exception as exc:
        db.rollback()
        safe_err = redact_sensitive_text(str(exc)) or type(exc).__name__
        logger.warning("Worker job %s failed: %s", job_id, safe_err)
        failed_job = db.get(AIJob, job_id)
        if failed_job is not None:
            failed_job.status = "FAILED"
            failed_job.error_message = safe_err[:1000]
            failed_job.finished_at = utc_now()
            db.commit()
            db.refresh(failed_job)
        if raise_on_error:
            raise
        assert failed_job is not None
        return _serialize_basic(failed_job)
