"""Schemas Pydantic para health check e respostas de erro."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ComponentHealth(BaseModel):
    status: Literal["healthy", "degraded", "unhealthy", "ready", "not_configured"]
    details: dict[str, Any] = Field(default_factory=dict)


class HealthComponents(BaseModel):
    database: ComponentHealth
    storage: ComponentHealth
    ai_configuration: ComponentHealth
    redis: ComponentHealth | None = None
    object_storage: ComponentHealth | None = None
    worker: ComponentHealth | None = None


class HealthResponse(BaseModel):
    status: Literal["healthy", "unhealthy"]
    app_name: str
    version: str
    environment: str
    timestamp: datetime
    components: HealthComponents


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail
