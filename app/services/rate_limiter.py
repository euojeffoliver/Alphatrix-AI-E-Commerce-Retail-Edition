"""Rate limiter por janela deslizante em RAM ou Redis para multi-worker."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class RateLimiter(Protocol):
    """Contrato único de controle de taxa compartilhado entre RAM e Redis."""

    def check(self, key: str) -> tuple[bool, int]: ...

    def reset(self) -> None: ...


class SlidingWindowRateLimiter:
    """Controla requisicoes por cliente dentro de uma janela movel (padrao: 60s)."""

    def __init__(self, *, max_requests_per_minute: int, window_seconds: int = 60) -> None:
        self.max_requests = max(1, int(max_requests_per_minute))
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, int]:
        """Registra um acesso e retorna `(permitido, aguardar_segundos)`."""
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            # Limpa chaves antigas periodicamente para evitar crescimento ilimitado de RAM
            if len(self._buckets) > 2048:
                stale = [
                    k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff
                ]
                for k in stale:
                    del self._buckets[k]

            bucket = self._buckets[key]
            # Remove registros fora da janela atual
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= self.max_requests:
                oldest = bucket[0]
                retry_after = max(1, int(self.window_seconds - (now - oldest)) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


class RedisSlidingWindowRateLimiter:
    """Rate limiter distribuído em Redis (ZSET) para múltiplas réplicas/workers."""

    def __init__(
        self,
        redis_client: Any,
        *,
        max_requests_per_minute: int,
        window_seconds: int = 60,
        key_prefix: str = "alphatrix:rl:",
        fail_closed: bool = False,
    ) -> None:
        self._client = redis_client
        self.max_requests = max(1, int(max_requests_per_minute))
        self.window_seconds = window_seconds
        self._prefix = key_prefix
        self._fail_closed = fail_closed

    def _key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def check(self, key: str) -> tuple[bool, int]:
        now = time.time()
        cutoff = now - self.window_seconds
        redis_key = self._key(key)

        try:
            # Registra e conta na mesma transacao do Redis: uma rajada nao passa entre a conta e o registro
            member = f"{now:.6f}:{secrets.token_hex(4)}"
            pipe = self._client.pipeline()
            pipe.zremrangebyscore(redis_key, "-inf", cutoff)
            pipe.zadd(redis_key, {member: now})
            pipe.zcard(redis_key)
            pipe.zrange(redis_key, 0, 0, withscores=True)
            pipe.expire(redis_key, self.window_seconds + 5)
            _removed, _added, count, oldest_items, _expire = pipe.execute()

            if int(count) > self.max_requests:
                # A recusada nao conta, senao insistir aumentaria a espera
                self._client.zrem(redis_key, member)
                oldest_ts = float(oldest_items[0][1]) if oldest_items else now
                retry_after = max(1, int(self.window_seconds - (now - oldest_ts)) + 1)
                return False, retry_after

            return True, 0
        except Exception as exc:
            logger.warning("Redis rate limiter falhou para chave '%s': %s", key, exc)
            if self._fail_closed:
                return False, 5
            return True, 0

    def reset(self) -> None:
        try:
            keys = list(self._client.scan_iter(match=f"{self._prefix}*"))
            if keys:
                self._client.delete(*keys)
        except Exception as exc:
            logger.warning("Falha ao limpar chaves de rate limit no Redis: %s", exc)
