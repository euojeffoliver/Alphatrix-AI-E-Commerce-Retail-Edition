"""Rate limiter em memoria por janela deslizante para rotas criticas."""

from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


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
        """Clear all rate-limit buckets (useful in isolated tests)."""
        with self._lock:
            self._buckets.clear()
