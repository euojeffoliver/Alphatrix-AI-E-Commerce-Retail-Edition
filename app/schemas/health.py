"""Schemas Pydantic para health check e respostas de erro."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class ComponentHealth(BaseModel):
    """Health report for an individual subsystem component."""

    status: Literal["healthy", "degraded", "unhealthy", "ready", "not_configured"]
    details: dict[str, Any] = Field(default_factory=dict)


class HealthComponents(BaseModel):
    """Structured map of core platform subsystems."""

    database: ComponentHealth
    storage: ComponentHealth
    ai_configuration: ComponentHealth
    redis: ComponentHealth | None = None
    object_storage: ComponentHealth | None = None
    worker: ComponentHealth | None = None


class HealthResponse(BaseModel):
    """Top-level health check response payload."""

    status: Literal["healthy", "unhealthy"]
    app_name: str
    version: str
    environment: str
    timestamp: datetime
    components: HealthComponents


class ErrorDetail(BaseModel):
    """Standardized error detail structure."""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None


class ErrorResponse(BaseModel):
    """Envelope returned by all structured API error handlers."""

    error: ErrorDetail
