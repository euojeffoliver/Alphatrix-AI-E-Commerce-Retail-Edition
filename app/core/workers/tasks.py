"""Executores deterministicos de jobs persistidos em AIJob."""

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
    """Carrega um AIJob do banco, executa a tarefa correspondente e persiste COMPLETED ou FAILED."""
    cfg = settings or get_settings()
    job = db.get(AIJob, job_id)
    if job is None:
        raise ResourceNotFoundError(f"AIJob '{job_id}' não encontrado.")
    if job.status in {"CANCELLED", "COMPLETED"}:
        return _serialize_basic(job)

    claim_res = db.execute(
        update(AIJob)
        .where(
            AIJob.id == job_id,
            AIJob.status.in_(("QUEUED", "FAILED")),
        )
        .values(
            status="PROCESSING",
            attempts=func.coalesce(AIJob.attempts, 0) + 1,
            started_at=utc_now(),
            error_message=None,
        )
    )
    db.commit()
    if claim_res.rowcount != 1:
        db.expire_all()
        current = db.get(AIJob, job_id)
        if current is None:
            raise ResourceNotFoundError(f"AIJob '{job_id}' não encontrado.")
        return _serialize_basic(current)
    db.expire_all()
    job = db.get(AIJob, job_id)
    if job is None:
        raise ResourceNotFoundError(f"AIJob '{job_id}' não encontrado.")

    payload = dict(job.payload_json or {})
    actor = db.get(User, job.requested_by_user_id) if job.requested_by_user_id else None

    try:
        if job.job_type != "ai_product_pipeline":
            raise DomainValidationError(f"Tipo de job desconhecido: {job.job_type}")

        product_id = int(job.product_id or payload.get("product_id") or 0)
        res = run_ai_product_pipeline(
            db,
            product_id=product_id,
            storage=storage,
            settings=cfg,
            actor_user=actor,
            style_hint=str(payload.get("style_hint") or "clean_studio"),
            instructions=payload.get("instructions"),
            apply_generated_title=bool(payload.get("apply_generated_title", True)),
            approver_phone_e164=payload.get("approver_phone_e164"),
            source_channel=str(payload.get("source_channel") or "worker"),
            vision_provider=vision_provider,
            copy_provider=copy_provider,
            image_provider=image_provider,
            whatsapp_sender=whatsapp_sender,
        )

        # Mantem apenas resumo seguro em result_json sem expor codigos secretos em listagens
        job = db.get(AIJob, job_id)
        assert job is not None
        job.status = "COMPLETED"
        job.version_id = int(res["version_id"])
        job.result_json = {
            "product_id": res["product_id"],
            "sku": res["sku"],
            "version_id": res["version_id"],
            "version_number": res["version_number"],
            "workflow_status": res["workflow_status"],
            "official_price": res["official_price"],
            "commercial_title": res["commercial_title"],
            "commercial_description": res["commercial_description"],
            "original_image_url": res["original_image_url"],
            "ai_image_url": res["ai_image_url"],
            "approval_id": res["approval_id"],
            "code_hint": res["code_hint"],
            "expires_at": res["expires_at"],
            "whatsapp_dispatch": res["whatsapp_dispatch"],
        }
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
