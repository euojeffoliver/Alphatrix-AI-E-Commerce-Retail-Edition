"""Fabrica de embeddings Gemini com envio em lotes e retry automatico para erro 429."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from langchain_core.embeddings import Embeddings
from langchain_google_genai import GoogleGenerativeAIEmbeddings

from app.config import Settings, get_settings
from app.exceptions import ConfigurationError
from app.services.ai_usage_service import record_usage

logger = logging.getLogger(__name__)

_RETRY_DELAY_RE = re.compile(r"retry\s*(?:in|delay['\":\s]*)\s*(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)


def _is_rate_limit_error(exc: Exception) -> bool:
    text = str(exc).upper()
    return "429" in text or "RESOURCE_EXHAUSTED" in text or "QUOTA" in text


def _extract_retry_seconds(exc: Exception, attempt: int) -> float:
    match = _RETRY_DELAY_RE.search(str(exc))
    if match:
        parsed = float(match.group(1))
        return min(70.0, max(5.0, parsed + 2.0))
    return min(65.0, 10.0 * (2**attempt))


class RateLimitedEmbeddings(Embeddings):
    """Divide embeddings grandes em lotes com pausa curta para evitar erro de cota (429)."""

    def __init__(
        self,
        inner: Embeddings,
        *,
        model_name: str,
        batch_size: int = 20,
        batch_delay_seconds: float = 1.5,
        max_retries: int = 4,
    ) -> None:
        self._inner = inner
        self.model = model_name
        self.batch_size = max(1, batch_size)
        self.batch_delay_seconds = max(0.0, batch_delay_seconds)
        self.max_retries = max(0, max_retries)

    def _call_with_retry(self, fn, *args):  # type: ignore[no-untyped-def]
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn(*args)
            except Exception as exc:
                last_exc = exc
                if not _is_rate_limit_error(exc) or attempt >= self.max_retries:
                    raise
                wait_sec = _extract_retry_seconds(exc, attempt)
                logger.warning(
                    "Embedding rate limit (429) on attempt %d/%d; retrying in %.1fs...",
                    attempt + 1,
                    self.max_retries,
                    wait_sec,
                )
                time.sleep(wait_sec)
        assert last_exc is not None
        raise last_exc

    def _metered(self, fn: Any, payload: str | list[str]) -> Any:
        """A API de embeddings nao devolve os tokens: a conta usa 4 letras por token."""
        started = time.perf_counter()
        size = len(payload) if isinstance(payload, str) else sum(map(len, payload))
        try:
            result = self._call_with_retry(fn, payload)
        except Exception as exc:
            record_usage(model=self.model, started=started, error=exc, agent="busca_documentos")
            raise
        record_usage(
            model=self.model,
            input_tokens=size // 4,
            started=started,
            agent="busca_documentos",
        )
        return result

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        if len(texts) <= self.batch_size:
            return self._metered(self._inner.embed_documents, texts)

        all_vectors: list[list[float]] = []
        total_batches = (len(texts) + self.batch_size - 1) // self.batch_size

        for batch_idx, start in enumerate(range(0, len(texts), self.batch_size), start=1):
            batch = texts[start : start + self.batch_size]
            logger.info(
                "Embedding batch %d/%d (%d/%d chunks)...",
                batch_idx,
                total_batches,
                min(start + len(batch), len(texts)),
                len(texts),
            )
            vectors = self._metered(self._inner.embed_documents, batch)
            all_vectors.extend(vectors)

            if batch_idx < total_batches and self.batch_delay_seconds > 0:
                time.sleep(self.batch_delay_seconds)

        return all_vectors

    def embed_query(self, text: str) -> list[float]:
        return self._metered(self._inner.embed_query, text)


def get_embedding_model(
    settings: Settings | None = None,
    *,
    model: str | None = None,
    task_type: str | None = None,
) -> Embeddings:
    """Cliente que transforma texto em vetor, respeitando o limite de chamadas do Gemini."""
    resolved = settings or get_settings()
    if not resolved.is_gemini_configured or resolved.google_api_key is None:
        raise ConfigurationError(
            "Erro de API KEY: GOOGLE_API_KEY is not configured. Set GOOGLE_API_KEY in your .env file to generate embeddings.",
            details={"env_var": "GOOGLE_API_KEY"},
        )

    effective_model = model or resolved.gemini_embedding_model
    kwargs: dict[str, str] = {
        "model": effective_model,
        "google_api_key": resolved.google_api_key.get_secret_value(),
    }
    if task_type:
        kwargs["task_type"] = task_type

    raw_embeddings = GoogleGenerativeAIEmbeddings(**kwargs)
    return RateLimitedEmbeddings(
        raw_embeddings,
        model_name=effective_model,
        batch_size=20,
        batch_delay_seconds=1.5,
        max_retries=4,
    )
