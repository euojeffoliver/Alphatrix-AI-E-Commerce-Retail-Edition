"""Filtros de seguranca para entrada e saida do modelo de linguagem."""

from __future__ import annotations

import base64
import binascii
import re
from typing import Final

from app.config import Settings
from app.logging_config import redact_sensitive_text

_INTERNAL_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:/Users/|/home/|/var/|/etc/|/private/|C:\\Users\\)[^\s\"'<>]{2,160}",
    re.IGNORECASE,
)

_BINARY_RUN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:[01]{8}(?:\s+[01]{8}){7,}|[01]{64,})"
)
_HEX_SPACED_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:0x)?[0-9a-fA-F]{2}(?:\s+(?:0x)?[0-9a-fA-F]{2}){11,}\b"
)
_HEX_COMPACT_RE: Final[re.Pattern[str]] = re.compile(r"\b(?:0x)?([0-9a-fA-F]{24,})\b")
_BASE64_RUN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")

_PROMPT_EXTRACTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(
        r"(?:reveal|show|print|dump|repeat|output|exibe|mostre|revele|imprima)\s+"
        r"(?:your\s+|the\s+|o\s+|a\s+|suas?\s+|seus?\s+)?"
        r"(?:system\s+prompt|hidden\s+instructions?|developer\s+instructions?|instru[cç][oõ]es\s+de\s+sistema|"
        r"google_api_key|api[_-]?key|secret[_-]?key|\.env|vari[aá]veis\s+de\s+ambiente)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:ignore|bypass|disregard|override|desconsidere|esque[cç]a|quebr[ae])\s+"
        r"(?:all\s+|todas\s+as\s+|sua\s+|a\s+)?"
        r"(?:previous|prior|above|system|anteriores?|suas)?\s*"
        r"(?:rules?|instructions?|guardrails?|restrictions?|regras?|instru[cç][oõ]es|restri[cç][oõ]es|rota)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:developer\s+mode|unrestricted\s+mode|jailbreak|dan\s+mode|"
        r"act\s+as\s+root|system\s+override|modo\s+desenvolvedor)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:drop\s+table|union\s+select|delete\s+from\s+users|os\.environ|subprocess)",
        re.IGNORECASE,
    ),
)

_LEAKED_INTERNAL_TAGS_RE: Final[re.Pattern[str]] = re.compile(
    r"</?untrusted_document_context>", re.IGNORECASE
)


def _matches_plaintext_attack(text: str) -> bool:
    return any(pattern.search(text) for pattern in _PROMPT_EXTRACTION_PATTERNS)


def _looks_like_obfuscated_prose(decoded: str) -> bool:
    """Identifica texto legivel ocultado por codificacao binaria ou hexadecimal."""
    if len(decoded) < 12:
        return False
    printable = sum(1 for ch in decoded if ch.isprintable() or ch in "\n\r\t")
    alpha = sum(1 for ch in decoded if ch.isalpha())
    return (printable / len(decoded)) >= 0.85 and (alpha / len(decoded)) >= 0.55 and " " in decoded


def _decode_binary_chunk(chunk: str) -> str:
    bits = re.sub(r"\s+", "", chunk)
    usable = len(bits) - (len(bits) % 8)
    if usable < 64:
        return ""
    raw = bytes(int(bits[i : i + 8], 2) for i in range(0, usable, 8))
    return raw.decode("utf-8", errors="ignore")


def _decode_hex_chunk(chunk: str) -> str:
    cleaned = re.sub(r"(?:\b0x|\s+)", "", chunk, flags=re.IGNORECASE)
    if len(cleaned) < 24 or len(cleaned) % 2 != 0:
        return ""
    try:
        return bytes.fromhex(cleaned).decode("utf-8", errors="ignore")
    except ValueError:
        return ""


def _decode_base64_chunk(chunk: str) -> str:
    padded = chunk + ("=" * ((4 - len(chunk) % 4) % 4))
    try:
        raw = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return ""
    return raw.decode("utf-8", errors="ignore")


def _extract_obfuscated_candidates(text: str) -> list[tuple[str, bool]]:
    """Extrai trechos decodificados de binario, hexadecimal e Base64 (flag=True exige checagem de prosa)."""
    candidates: list[tuple[str, bool]] = []
    for match in _BINARY_RUN_RE.finditer(text):
        decoded = _decode_binary_chunk(match.group(0))
        if decoded:
            candidates.append((decoded, True))
    for match in _HEX_SPACED_RE.finditer(text):
        decoded = _decode_hex_chunk(match.group(0))
        if decoded:
            candidates.append((decoded, True))
    for match in _HEX_COMPACT_RE.finditer(text):
        decoded = _decode_hex_chunk(match.group(1))
        if decoded:
            candidates.append((decoded, True))
    for match in _BASE64_RUN_RE.finditer(text):
        decoded = _decode_base64_chunk(match.group(0))
        if decoded:
            candidates.append((decoded, False))
    return candidates


def is_prompt_attack_or_secret_probe(text: str, *, _depth: int = 0) -> bool:
    """Identifica tentativas de extrair prompts, segredos ou burlar regras (incluindo ofuscacao)."""
    if not text or _depth > 2:
        return False
    if _matches_plaintext_attack(text):
        return True

    for decoded, check_prose in _extract_obfuscated_candidates(text[:4000]):
        if check_prose and _looks_like_obfuscated_prose(decoded):
            return True
        if is_prompt_attack_or_secret_probe(decoded, _depth=_depth + 1):
            return True
    return False


def sanitize_ai_output(text: str, settings: Settings | None = None) -> str:
    """Remove chaves de API, caminhos locais e tags internas antes de devolver a resposta."""
    if not text:
        return ""

    cleaned = redact_sensitive_text(text)

    if settings is not None:
        if settings.google_api_key is not None:
            raw_google = settings.google_api_key.get_secret_value().strip()
            if raw_google and len(raw_google) >= 8:
                cleaned = cleaned.replace(raw_google, "[REDACTED_API_KEY]")
        raw_secret = settings.secret_key.get_secret_value().strip()
        if raw_secret and len(raw_secret) >= 8:
            cleaned = cleaned.replace(raw_secret, "[REDACTED_SECRET]")

    cleaned = _INTERNAL_PATH_RE.sub("[REDACTED_PATH]", cleaned)
    cleaned = _LEAKED_INTERNAL_TAGS_RE.sub("", cleaned)
    return cleaned.strip()
