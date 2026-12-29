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
from app.services.llm_factory import chat_choice, is_chat_configured

router = APIRouter(tags=["Health"])


def _check_directory(path: Path) -> bool:
    return path.exists() and path.is_dir() and os.access(path, os.W_OK)


def _worker_health(settings: Settings, redis_client: Any) -> ComponentHealth:
    heartbeat = read_worker_heartbeat(redis_client)
    if heartbeat is not None and heartbeat.get("alive"):
        return ComponentHealth(status="healthy", details={"mode": "redis", "alive": True, **heartbeat})
    if settings.worker_mode == "redis":
        return ComponentHealth(
            status="degraded",
            details={"mode": "redis", "alive": False, "hint": "Worker heartbeat not detected"},
        )
    return ComponentHealth(status="ready", details={"mode": "inline_fallback", "alive": True})


def _build_health_report(
    settings: Settings,
    db_manager: DatabaseManager,
    *,
    redis_client: Any = None,
    object_storage: ObjectStorage | None = None,
) -> HealthResponse:
    """Confere banco, pastas, Redis, arquivos, IA e worker. Nao mostra segredo nem caminho de pasta."""

    def up_or_down(result: Any) -> str:
        return "healthy" if result else "unhealthy"

    database = db_manager.check_health()
    folders = {
        "documents": _check_directory(settings.resolved_documents_dir),
        "vector_store": _check_directory(settings.resolved_vector_store_dir),
        "uploads": _check_directory(settings.resolved_uploads_dir),
    }
    folders_ok = all(folders.values())
    redis = check_redis_health(redis_client)
    files = (
        object_storage.check_health()
        if object_storage is not None
        else {"backend": settings.storage_backend, "healthy": folders_ok}
    )

    components = {
        "database": ComponentHealth(
            status=up_or_down(database.get("healthy")),
            details={"dialect": database.get("dialect", "unknown"), "latency_ms": database.get("latency_ms")},
        ),
        "storage": ComponentHealth(
            status="healthy" if folders_ok else "degraded",
            details={"directories_writable": folders, "backend": settings.storage_backend},
        ),
        "redis": ComponentHealth(
            status=up_or_down(redis.get("healthy")) if redis.get("configured") else "not_configured",
            details=redis,
        ),
        "object_storage": ComponentHealth(status=up_or_down(files.get("healthy")), details=files),
        "ai_configuration": ComponentHealth(
            status="ready" if is_chat_configured(settings) else "not_configured",
            details={
                "gemini_api_key_configured": settings.is_gemini_configured,
                "llm_model": chat_choice(settings)[1],
                "embedding_model": settings.gemini_embedding_model,
            },
        ),
        "worker": _worker_health(settings, redis_client),
    }
    if settings.app_env == "production":
        # A pagina e publica: em producao mostra so se esta de pe, sem dizer com o que
        components = {name: ComponentHealth(status=c.status, details={}) for name, c in components.items()}

    everything_ok = folders_ok and all(part.get("healthy") for part in (database, redis, files))
    return HealthResponse(
        status=up_or_down(everything_ok),
        app_name=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp=datetime.now(timezone.utc),
        components=HealthComponents(**components),
    )


@router.get("/health", response_model=HealthResponse)
@router.get("/api/v1/health", response_model=HealthResponse, include_in_schema=True)
def health_check(request: Request, response: Response) -> HealthResponse:
    """Responde 200 com tudo de pe e 503 quando algo essencial caiu."""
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
