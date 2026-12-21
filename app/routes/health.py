"""Endpoints de health check para monitoramento da aplicacao e do banco."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from typing import Any

from fastapi import APIRouter, Request, Response, status

from app.config import Settings
from app.core.cache.redis_factory import check_redis_health
from app.core.storage.base import ObjectStorage
from app.core.workers.queue import read_worker_heartbeat
from app.database.session import DatabaseManager
from app.schemas.health import ComponentHealth, HealthComponents, HealthResponse

router = APIRouter(tags=["Health"])


def _check_directory(path: Path) -> bool:
    """Return True if a directory exists and is writable."""
    return path.exists() and path.is_dir() and os.access(path, os.W_OK)


def _build_health_report(
    settings: Settings,
    db_manager: DatabaseManager,
    *,
    redis_client: Any = None,
    object_storage: ObjectStorage | None = None,
) -> HealthResponse:
    """Inspect core subsystems without exposing secrets or sensitive paths."""
    db_result = db_manager.check_health()
    db_healthy = bool(db_result.get("healthy"))
    db_component = ComponentHealth(
        status="healthy" if db_healthy else "unhealthy",
        details={
            "dialect": db_result.get("dialect", "unknown"),
            "latency_ms": db_result.get("latency_ms"),
        },
    )

    storage_checks = {
        "documents": _check_directory(settings.resolved_documents_dir),
        "vector_store": _check_directory(settings.resolved_vector_store_dir),
        "uploads": _check_directory(settings.resolved_uploads_dir),
    }
    storage_healthy = all(storage_checks.values())
    storage_component = ComponentHealth(
        status="healthy" if storage_healthy else "degraded",
        details={
            "directories_writable": storage_checks,
            "backend": settings.storage_backend,
        },
    )

    redis_res = check_redis_health(redis_client)
    redis_healthy = bool(redis_res.get("healthy"))
    redis_component = ComponentHealth(
        status=(
            "not_configured"
            if not redis_res.get("configured")
            else ("healthy" if redis_healthy else "unhealthy")
        ),
        details=redis_res,
    )

    obj_res = (
        object_storage.check_health()
        if object_storage is not None
        else {"backend": settings.storage_backend, "healthy": storage_healthy}
    )
    obj_healthy = bool(obj_res.get("healthy"))
    obj_component = ComponentHealth(
        status="healthy" if obj_healthy else "unhealthy",
        details=obj_res,
    )

    ai_component = ComponentHealth(
        status="ready" if settings.is_gemini_configured else "not_configured",
        details={
            "gemini_api_key_configured": settings.is_gemini_configured,
            "llm_model": settings.gemini_llm_model,
            "embedding_model": settings.gemini_embedding_model,
        },
    )

    hb = read_worker_heartbeat(redis_client)
    if hb is not None and hb.get("alive"):
        worker_component = ComponentHealth(
            status="healthy",
            details={"mode": "redis", "alive": True, **hb},
        )
    elif settings.worker_mode == "redis":
        worker_component = ComponentHealth(
            status="degraded",
            details={"mode": "redis", "alive": False, "hint": "Worker heartbeat not detected"},
        )
    else:
        worker_component = ComponentHealth(
            status="ready",
            details={"mode": "inline_fallback", "alive": True},
        )

    overall_healthy = db_healthy and storage_healthy and redis_healthy and obj_healthy

    # Em producao, omite detalhes internos (nomes de modelos, dialeto, caminhos) no /health publico
    if settings.app_env == "production":
        db_component = ComponentHealth(status=db_component.status, details={})
        storage_component = ComponentHealth(status=storage_component.status, details={})
        ai_component = ComponentHealth(status=ai_component.status, details={})
        redis_component = ComponentHealth(status=redis_component.status, details={})
        obj_component = ComponentHealth(status=obj_component.status, details={})
        worker_component = ComponentHealth(status=worker_component.status, details={})

    return HealthResponse(
        status="healthy" if overall_healthy else "unhealthy",
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
        components=HealthComponents(
            database=db_component,
            storage=storage_component,
            ai_configuration=ai_component,
            redis=redis_component,
            object_storage=obj_component,
            worker=worker_component,
        ),
    )


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Application health check",
    description="Verify FastAPI readiness, database connectivity, storage, Redis, and AI configuration status.",
)
@router.get(
    "/api/v1/health",
    response_model=HealthResponse,
    summary="Versioned API health check",
    include_in_schema=True,
)
async def health_check(request: Request, response: Response) -> HealthResponse:
    """Return subsystem health status (200 when healthy, 503 when unhealthy)."""
    settings: Settings = request.app.state.settings
    db_manager: DatabaseManager = request.app.state.db_manager

    report = _build_health_report(
        settings=settings,
        db_manager=db_manager,
        redis_client=getattr(request.app.state, "redis_client", None),
        object_storage=getattr(request.app.state, "object_storage", None),
    )
    if report.status != "healthy":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return report
