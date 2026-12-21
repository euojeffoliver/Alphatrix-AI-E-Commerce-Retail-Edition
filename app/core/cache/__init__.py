"""Adaptadores de cache distribuido (Redis) para sessao e rate limiting."""

from app.core.cache.redis_factory import check_redis_health, create_redis_client

__all__ = ["check_redis_health", "create_redis_client"]
