"""Conexao com o Redis. No desenvolvimento ele e opcional, e a memoria do processo assume."""

from __future__ import annotations

import logging
import time
from typing import Any

import redis
from redis.exceptions import RedisError

from app.config import Settings
from app.logging_config import redact_sensitive_text

logger = logging.getLogger(__name__)


def create_redis_client(
    settings: Settings,
    *,
    client_override: Any = None,
) -> Any | None:
    """Cria cliente Redis configurado via REDIS_URL ou retorna None quando nao configurado."""
    if client_override is not None:
        return client_override
    if not settings.redis_url:
        return None
    return redis.Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


def check_redis_health(client: Any | None) -> dict[str, Any]:
    """Verifica conectividade Redis sem expor credenciais da URL."""
    if client is None:
        return {"configured": False, "healthy": True, "backend": "in_memory"}

    started = time.perf_counter()
    try:
        pong = bool(client.ping())
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        return {
            "configured": True,
            "healthy": pong,
            "backend": "redis",
            "latency_ms": latency_ms,
        }
    except (RedisError, OSError, ValueError, RuntimeError) as exc:
        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        safe_err = redact_sensitive_text(str(exc))[:180]
        logger.warning("Redis health check failed (%s): %s", type(exc).__name__, safe_err)
        return {
            "configured": True,
            "healthy": False,
            "backend": "redis",
            "latency_ms": latency_ms,
            "error": safe_err,
        }
