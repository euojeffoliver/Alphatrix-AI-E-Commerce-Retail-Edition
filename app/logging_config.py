"""Configuracao de logs com mascara automatica para chaves e tokens."""

from __future__ import annotations

import logging
import re
import sys
from typing import Final

_SENSITIVE_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Assinatura dos links do entregador e da equipe
    (re.compile(r"(/(?:entrega|equipe/pedido|equipe/atendimento)/[^/\s]+/)[^/\s?]+"), r"\1[REDACTED]"),
    # Chaves Google API (prefixo AIza)
    (re.compile(r"AIza[0-9A-Za-z\-_]{20,}"), "[REDACTED_GOOGLE_API_KEY]"),
    # Chaves da OpenAI, da Anthropic, do OpenRouter e do Groq
    (re.compile(r"\b(?:sk-|gsk_)[A-Za-z0-9_\-]{16,}"), "[REDACTED_AI_API_KEY]"),
    # Tokens Bearer em cabecalhos
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1[REDACTED_TOKEN]"),
    # Credenciais embutidas em URLs (ex.: redis://:senha@host ou postgres://user:pass@host)
    (re.compile(r"((?:redis|rediss|postgres|postgresql|amqp|https?)://[^/\s:@]*:)[^@\s/]+(@)", re.IGNORECASE), r"\1[REDACTED]\2"),
    # Pares genericos de segredos/senhas
    (
        re.compile(
            r"((?:api[_-]?key|secret[_-]?key|password|passwd|token)\s*[:=]\s*)['\"]?[^\s,'\";]+['\"]?",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    # JIDs do WhatsApp (contem telefone pessoal)
    (re.compile(r"\b\d{8,15}(?::\d+)?@(?:s\.whatsapp\.net|lid|g\.us)\b", re.IGNORECASE), "[REDACTED_WHATSAPP_JID]"),
    # CPF formatado (PII)
    (re.compile(r"\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"), "[REDACTED_CPF]"),
)

# Contatos: mascarados nos logs, mas legitimos na conversa (telefone do cliente, e-mail da loja)
_CONTACT_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Enderecos de e-mail (PII)
    (re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"), "[REDACTED_EMAIL]"),
    # Telefones BR / E.164 (PII) — evita falso positivo em datas ISO ou codigos de pedido
    (re.compile(r"(?<!\d)\+?55\s*\(?\d{2}\)?\s*9?\d{4}[-\s]?\d{4}(?!\d)"), "[REDACTED_PHONE]"),
    (re.compile(r"(?<!\d)\(\d{2}\)\s*9?\d{4}[-\s]?\d{4}(?!\d)"), "[REDACTED_PHONE]"),
    (re.compile(r"(?<![\w-])\d{2}\s*9\d{4}[-\s]?\d{4}(?![\w-])"), "[REDACTED_PHONE]"),
)


_CONTROL_CHARS: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")

# Chaves sem prefixo, como a da Mistral, nao tem formato para reconhecer: so o valor exato
_KNOWN_SECRETS: set[str] = set()


def hide_always(secret: str) -> None:
    """Uma chave em uso passa a ser apagada de qualquer log deste processo."""
    if len(secret) >= 8:
        _KNOWN_SECRETS.add(secret)


def redact_sensitive_text(message: str, *, keep_contacts: bool = False) -> str:
    """Remove credenciais e PII; `keep_contacts` preserva telefone e e-mail em respostas ao cliente."""
    sanitized = message
    for secret in tuple(_KNOWN_SECRETS):
        sanitized = sanitized.replace(secret, "[REDACTED_AI_API_KEY]")
    patterns = _SENSITIVE_PATTERNS if keep_contacts else _SENSITIVE_PATTERNS + _CONTACT_PATTERNS
    for pattern, replacement in patterns:
        sanitized = pattern.sub(replacement, sanitized)
    return sanitized


class SensitiveDataFilter(logging.Filter):
    """Apaga senhas, chaves e telefones antes de a linha ser gravada."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            sanitized = redact_sensitive_text(rendered)
            if sanitized != rendered:
                record.msg = sanitized
                record.args = ()
        except (TypeError, ValueError, KeyError):
            # Uma linha mal formada nao pode derrubar o log
            pass
        return True


class OneLineFormatter(logging.Formatter):
    """Mostra quebra de linha e caractere de controle como texto.

    Sem isto, quem escrevesse uma quebra em um campo criaria uma linha falsa no log.
    """

    def formatMessage(self, record: logging.LogRecord) -> str:
        line = super().formatMessage(record)
        return _CONTROL_CHARS.sub(lambda found: found.group().encode("unicode_escape").decode("ascii"), line)


def configure_logging(log_level: str = "INFO") -> None:
    numeric_level = getattr(logging, log_level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(numeric_level)

    formatter = OneLineFormatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    # Sem isto, cada reinicio repetiria as linhas do log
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

    # Bibliotecas que falam demais
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(numeric_level)
