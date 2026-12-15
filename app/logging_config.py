"""Configuracao de logs com mascara automatica para chaves e tokens."""

from __future__ import annotations

import logging
import re
import sys
from typing import Final

_SENSITIVE_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Chaves Google API (prefixo AIza)
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_GOOGLE_API_KEY]"),
    # Tokens Bearer em cabecalhos
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    # Pares genericos de segredos/senhas
    (
        re.compile(
            r"((?:api[_-]?key|secret[_-]?key|password|passwd|token)\s*[:=]\s*)['\"]?[^\s,'\";]+['\"]?",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
)


def redact_sensitive_text(message: str) -> str:
    """Redact common credentials and secret tokens from log strings."""
    sanitized = message
    for pattern, replacement in _SENSITIVE_PATTERNS:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


class SensitiveDataFilter(logging.Filter):
    """Logging filter that strips secrets before log records are emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            sanitized = redact_sensitive_text(rendered)
            if sanitized != rendered:
                record.msg = sanitized
                record.args = ()
        except Exception:
            # Never break logging if formatting fails
            pass
        return True


def configure_logging(log_level: str = "INFO") -> None:
    """Configure application-wide structured logging with secret redaction."""
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    # Avoid duplicating handlers across reloads or tests
    if not root_logger.handlers:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(SensitiveDataFilter())
        root_logger.addHandler(stream_handler)
    else:
        for handler in root_logger.handlers:
            handler.setFormatter(formatter)
            if not any(isinstance(f, SensitiveDataFilter) for f in handler.filters):
                handler.addFilter(SensitiveDataFilter())

    # Quiet overly verbose third-party loggers in default runs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(numeric_level)
