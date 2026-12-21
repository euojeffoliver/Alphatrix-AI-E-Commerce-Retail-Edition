"""Hooks modulares de observabilidade (Sentry e OpenTelemetry opcionais via .env)."""

from __future__ import annotations

import importlib
import logging
from typing import Any

from fastapi import FastAPI

from app.config import Settings

logger = logging.getLogger(__name__)


def init_observability(settings: Settings, application: FastAPI) -> dict[str, Any]:
    """Inicializa Sentry e OpenTelemetry apenas quando habilitados e instalados no ambiente."""
    state: dict[str, Any] = {
        "sentry_enabled": False,
        "otel_enabled": False,
        "service_name": settings.otel_service_name,
    }

    dsn = settings.sentry_dsn.get_secret_value().strip() if settings.sentry_dsn else ""
    if dsn:
        try:
            sentry_sdk = importlib.import_module("sentry_sdk")
            sentry_sdk.init(
                dsn=dsn,
                environment=settings.app_env,
                release=settings.app_version,
                send_default_pii=False,
                traces_sample_rate=0.1 if settings.app_env == "production" else 0.0,
            )
            state["sentry_enabled"] = True
            logger.info("Sentry observability enabled (env=%s)", settings.app_env)
        except ImportError:
            logger.info("SENTRY_DSN configured but sentry-sdk not installed; skipping hook.")
        except Exception as exc:
            logger.warning("Failed to initialize Sentry hook cleanly: %s", type(exc).__name__)

    if settings.otel_enabled:
        try:
            trace = importlib.import_module("opentelemetry.trace")
            sdk_trace = importlib.import_module("opentelemetry.sdk.trace")
            resource_mod = importlib.import_module("opentelemetry.sdk.resources")
            res = resource_mod.Resource.create({"service.name": settings.otel_service_name})
            provider = sdk_trace.TracerProvider(resource=res)
            trace.set_tracer_provider(provider)
            try:
                fastapi_inst = importlib.import_module("opentelemetry.instrumentation.fastapi")
                fastapi_inst.FastAPIInstrumentor.instrument_app(application)
            except ImportError:
                pass
            state["otel_enabled"] = True
            logger.info("OpenTelemetry tracer initialized (service=%s)", settings.otel_service_name)
        except ImportError:
            logger.info("OTEL_ENABLED=true but opentelemetry packages not installed; skipping hook.")
        except Exception as exc:
            logger.warning("Failed to initialize OpenTelemetry hook cleanly: %s", type(exc).__name__)

    return state
