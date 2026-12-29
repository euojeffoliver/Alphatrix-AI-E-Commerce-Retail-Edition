"""Constantes e utilitarios compartilhados entre os dominios operacionais."""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

DELIVERY_OPEN_HOUR = 8
DELIVERY_CLOSE_HOUR = 19  # Janelas de 2h: 08:00, 10:00, 12:00, 14:00, 16:00, 18:00
DELIVERY_SLOT_DURATION_MINUTES = 120
MAX_DOWNSELL_ALTERNATIVES = 2

_DELIVERY_LOCKS_GUARD = threading.Lock()
_DELIVERY_DAY_LOCKS: dict[str, threading.RLock] = {}


@contextmanager
def acquire_delivery_day_lock(day_key: str) -> Iterator[None]:
    """Serializa verificacao e gravacao de janelas de entrega por data no processo."""
    with _DELIVERY_LOCKS_GUARD:
        lock = _DELIVERY_DAY_LOCKS.get(day_key)
        if lock is None:
            lock = threading.RLock()
            _DELIVERY_DAY_LOCKS[day_key] = lock
    with lock:
        yield


def _acquire_pg_delivery_advisory_lock(db: Session, day_key: str) -> None:
    """Adquire advisory lock transacional no PostgreSQL para serializar agendamentos no mesmo dia."""
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        lock_id = int.from_bytes(
            hashlib.sha256(f"delivery:{day_key}".encode()).digest()[:8], "big", signed=True
        )
        db.execute(text("SELECT pg_advisory_xact_lock(:lid)"), {"lid": lock_id})


def _is_delivery_overlap_integrity_error(exc: IntegrityError) -> bool:
    """Identifica violacao de exclusao/unicidade de janela de entrega (PostgreSQL 23P01 ou indice ativo)."""
    orig = getattr(exc, "orig", exc)
    pgcode = getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None)
    if pgcode == "23P01":
        return True
    diag = getattr(orig, "diag", None)
    constraint_name = (getattr(diag, "constraint_name", None) or "").lower()
    if constraint_name in {"ex_deliveries_no_active_overlap", "uq_deliveries_active_slot_start"}:
        return True
    raw_msg = f"{orig} {exc}".lower()
    return any(
        token in raw_msg
        for token in (
            "ex_deliveries_no_active_overlap",
            "uq_deliveries_active_slot_start",
            "conflicting key value violates exclusion constraint",
            "unique constraint failed: deliveries.scheduled_start",
        )
    )


def _is_delivery_idempotency_integrity_error(exc: IntegrityError) -> bool:
    """O banco recusou porque o mesmo agendamento ja foi gravado."""
    orig = getattr(exc, "orig", exc)
    diag = getattr(orig, "diag", None)
    constraint_name = (getattr(diag, "constraint_name", None) or "").lower()
    if constraint_name == "uq_deliveries_idempotency_key":
        return True
    raw_msg = f"{orig} {exc}".lower()
    return "uq_deliveries_idempotency_key" in raw_msg or "deliveries.idempotency_key" in raw_msg


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_phone_digits(raw: str | None) -> str:
    return re.sub(r"\D", "", raw or "")


def phone_search_values(raw: str | None) -> list[str]:
    """Formas em que um telefone completo costuma ser gravado; vazio se faltar numero."""
    digits = _normalize_phone_digits(raw)
    if len(digits) in {12, 13} and digits.startswith("55"):
        digits = digits[2:]
    if len(digits) not in {10, 11}:
        return []
    area, number = digits[:2], digits[2:]
    dashed = f"{number[:-4]}-{number[-4:]}"
    national = [digits, f"({area}) {dashed}", f"({area}) {number}", f"({area}){dashed}"]
    national += [f"{area} {dashed}", f"{area} {number}", f"{area}{dashed}"]
    return national + [f"{ddi}{form}" for form in national for ddi in ("55", "+55", "55 ", "+55 ")]


def _phone_key(raw: str | None) -> str:
    """DDD e 8 digitos finais: o WhatsApp as vezes entrega celular antigo sem o 9. Sem DDD, vazio."""
    digits = _normalize_phone_digits(raw).lstrip("0")
    if len(digits) in {12, 13} and digits.startswith("55"):
        digits = digits[2:]
    if len(digits) in {10, 11}:
        return digits[:2] + digits[-8:]
    return digits if len(digits) > 11 else ""


def _phone_matches(phone_a: str | None, phone_b: str | None) -> bool:
    key = _phone_key(phone_a)
    return bool(key) and key == _phone_key(phone_b)


def _fold_plain_text(raw: str | None) -> str:
    norm = unicodedata.normalize("NFKD", (raw or "").lower())
    without_accents = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9\s]", " ", without_accents)


def _meaningful_name_tokens(raw: str | None) -> set[str]:
    stop = {"da", "de", "do", "dos", "das", "e", "cliente", "sr", "sra"}
    return {
        tok
        for tok in _fold_plain_text(raw).split()
        if len(tok) >= 3 and tok not in stop
    }


def _mask_name(raw: str | None) -> str:
    parts = (raw or "").strip().split()
    if not parts:
        return "Cliente"
    if len(parts) == 1:
        p = parts[0]
        return f"{p[0]}{'*' * max(2, len(p) - 1)}"
    return f"{parts[0]} {parts[-1][0]}***"


def _mask_phone(raw: str | None) -> str:
    digits = _normalize_phone_digits(raw)
    if len(digits) < 4:
        return "****"
    return f"***-{digits[-4:]}"


def _extract_order_note_field(notes: str | None, label: str) -> str | None:
    if not notes:
        return None
    m = re.search(rf"{re.escape(label)}\s*:\s*([^|\n]+)", notes, re.IGNORECASE)
    return m.group(1).strip() if m else None
