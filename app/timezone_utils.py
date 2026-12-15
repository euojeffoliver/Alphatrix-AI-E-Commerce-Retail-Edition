"""Utilitarios oficiais de data e hora no fuso horario de Brasilia (America/Sao_Paulo)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BRASILIA_TZ = ZoneInfo("America/Sao_Paulo")

_WEEKDAYS_PT = (
    "Segunda-feira",
    "Terça-feira",
    "Quarta-feira",
    "Quinta-feira",
    "Sexta-feira",
    "Sábado",
    "Domingo",
)


def now_brasilia() -> datetime:
    """Retorna data e hora atuais no horario oficial de Brasilia."""
    return datetime.now(BRASILIA_TZ)


def to_brasilia(dt: datetime) -> datetime:
    """Converte um datetime (ingenuo assumido como UTC ou aware) para America/Sao_Paulo."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BRASILIA_TZ)


def normalize_wall_time_to_utc_slot(dt: datetime) -> datetime:
    """Normaliza horarios de agenda respeitando offsets explicitos (-03:00 / Brasilia) no wall-clock."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    offset = dt.utcoffset()
    if offset == timedelta(0):
        return dt.astimezone(timezone.utc)
    local_brt = dt.astimezone(BRASILIA_TZ)
    return datetime(
        local_brt.year,
        local_brt.month,
        local_brt.day,
        local_brt.hour,
        local_brt.minute,
        local_brt.second,
        tzinfo=timezone.utc,
    )


def format_brasilia_clock_context(now: datetime | None = None) -> str:
    """Resumo em portugues da data, hora e expediente comercial atual em Brasilia."""
    current = to_brasilia(now) if now is not None else now_brasilia()
    weekday = _WEEKDAYS_PT[current.weekday()]
    is_open = (
        (current.weekday() < 5 and 9 <= current.hour < 19)
        or (current.weekday() == 5 and 9 <= current.hour < 14)
    )
    status_txt = "loja aberta agora" if is_open else "loja fechada no momento (atendimento digital 24h)"
    return (
        f"Data e hora atual oficial em Brasília (America/Sao_Paulo, UTC-3): "
        f"{weekday}, {current.strftime('%d/%m/%Y às %H:%M')} — {status_txt} "
        f"(horário comercial da loja: Segunda a Sexta 09h às 19h, Sábados 09h às 14h, fechado aos domingos)."
    )


def validate_store_visit_schedule_brasilia(text: str) -> tuple[bool, str | None]:
    """Valida se o horario mencionado para visita/troca na loja cai no expediente de Brasilia."""
    lower = (text or "").lower()
    time_m = re.search(r"\b([01]?\d|2[0-3])\s*(?::|\bh\b|horas?\b)\s*([0-5]\d)?\b", lower)
    if not time_m:
        return True, None
    hour = int(time_m.group(1))
    is_sat = "sábado" in lower or "sabado" in lower
    is_sun = "domingo" in lower
    if is_sun:
        return False, "A loja não abre aos domingos. Escolha de segunda a sexta (09h às 19h) ou sábado (09h às 14h), horário de Brasília."
    if is_sat and (hour < 9 or hour >= 14):
        return False, "Aos sábados o atendimento na loja funciona das 09h às 14h (horário de Brasília)."
    if not is_sat and (hour < 9 or hour >= 19):
        return False, "O atendimento presencial funciona das 09h às 19h de segunda a sexta e das 09h às 14h aos sábados (horário de Brasília)."
    return True, None


def resolve_relative_iso_date_brasilia(text: str, now: datetime | None = None) -> str | None:
    """Resolve datas explicitas ou 'hoje'/'amanha' no fuso oficial de Brasilia (YYYY-MM-DD)."""
    current = to_brasilia(now) if now is not None else now_brasilia()
    iso_m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text or "")
    if iso_m:
        return iso_m.group(1)
    br_m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", text or "")
    if br_m:
        day, month = int(br_m.group(1)), int(br_m.group(2))
        yr_raw = br_m.group(3)
        year = (2000 + int(yr_raw)) if yr_raw and len(yr_raw) == 2 else (int(yr_raw) if yr_raw else current.year)
        try:
            return datetime(year, month, day, tzinfo=BRASILIA_TZ).strftime("%Y-%m-%d")
        except ValueError:
            pass
    lower = (text or "").lower()
    if "amanhã" in lower or "amanha" in lower:
        return (current + timedelta(days=1)).strftime("%Y-%m-%d")
    if "hoje" in lower:
        return current.strftime("%Y-%m-%d")
    return None
