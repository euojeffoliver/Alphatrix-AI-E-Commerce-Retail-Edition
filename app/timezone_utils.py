"""Utilitarios oficiais de data e hora no fuso horario de Brasilia (America/Sao_Paulo)."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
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


DEFAULT_OPENING_HOURS: dict[str, str] = {
    "mon_fri": "09h às 19h",
    "saturday": "09h às 14h",
    "sunday": "Fechado",
}

_HOURS_RANGE_RE = re.compile(
    r"^\s*(\d{1,2})(?:[h:](\d{2})?)?\s*(?:às|as|a|-|–)\s*(\d{1,2})(?:[h:](\d{2})?)?\s*$", re.IGNORECASE
)


def parse_opening_hours(text: str) -> tuple[int, int] | None:
    """Le '09h às 19h' ou '09:00-19:00' em minutos do dia. None = fechado; ValueError = formato invalido."""
    clean = (text or "").strip()
    if clean.lower() in {"", "fechado"}:
        return None
    match = _HOURS_RANGE_RE.match(clean)
    if not match:
        raise ValueError("Horário inválido")
    open_h, open_m, close_h, close_m = (int(g or 0) for g in match.groups())
    opening, closing = open_h * 60 + open_m, close_h * 60 + close_m
    if open_m > 59 or close_m > 59 or closing > 24 * 60 or opening >= closing:
        raise ValueError("Horário inválido")
    return opening, closing


def format_opening_hours(text: str) -> str:
    """'09h às 19h', '08h30 às 18h' ou 'Fechado'."""
    hours = parse_opening_hours(text)
    if hours is None:
        return "Fechado"
    return " às ".join(f"{m // 60:02d}h" + (f"{m % 60:02d}" if m % 60 else "") for m in hours)


def closed_days(hours: dict[str, Any] | None) -> frozenset[date]:
    """Feriados e outros dias em que a loja nao abre, marcados no painel."""
    return frozenset(date.fromisoformat(day) for day in (hours or {}).get("closed_dates") or [])


def _hours_on(day: date, hours: dict[str, Any] | None) -> tuple[int, int] | None:
    if day in closed_days(hours):
        return None
    return _week_hours(hours)["mon_fri" if day.weekday() < 5 else "saturday" if day.weekday() == 5 else "sunday"]


def is_open_at(now: datetime, hours: dict[str, Any] | None) -> bool:
    today = _hours_on(now.date(), hours)
    return today is not None and today[0] <= now.hour * 60 + now.minute < today[1]


def opens_some_day(hours: dict[str, Any] | None) -> bool:
    """Falso na loja que deixou a semana inteira fechada, como quem so vende pela internet."""
    return any(_week_hours(hours).values())


def next_opening(now: datetime, hours: dict[str, Any] | None) -> datetime | None:
    """Proxima abertura depois de agora. None = a loja nao abre."""
    for ahead in range(366):
        day = now.date() + timedelta(days=ahead)
        today = _hours_on(day, hours)
        if today is None:
            continue
        opening = datetime.combine(day, time(today[0] // 60, today[0] % 60), tzinfo=BRASILIA_TZ)
        if opening > now:
            return opening
    return None


def describe_opening(opening: datetime, now: datetime) -> str:
    """'amanhã, a partir das 07h' ou 'na segunda-feira, 28/12, a partir das 07h'."""
    ahead = (opening.date() - now.date()).days
    if ahead > 1:
        article = "no" if opening.weekday() >= 5 else "na"
        day = f"{article} {_WEEKDAYS_PT[opening.weekday()].lower()}, {opening:%d/%m}"
    else:
        day = "amanhã" if ahead else "hoje"
    hour = f"{opening:%H}h" + (f"{opening:%M}" if opening.minute else "")
    return f"{day}, a partir das {hour}"


def describe_closed_days(hours: dict[str, Any] | None, *, days_ahead: int = 60) -> str:
    """'25/12, 01/01'. Vazio quando nao ha dia fechado perto."""
    today = now_brasilia().date()
    near = sorted(day for day in closed_days(hours) if today <= day <= today + timedelta(days=days_ahead))
    return ", ".join(f"{day:%d/%m}" for day in near)


def _week_hours(hours: dict[str, str] | None) -> dict[str, tuple[int, int] | None]:
    """Expediente da semana; texto antigo fora do formato cai no horario padrao."""
    week: dict[str, tuple[int, int] | None] = {}
    for key, default in DEFAULT_OPENING_HOURS.items():
        try:
            week[key] = parse_opening_hours((hours or {}).get(key, default))
        except ValueError:
            week[key] = parse_opening_hours(default)
    return week


def _describe_hours(value: tuple[int, int] | None) -> str:
    if value is None:
        return "Fechado"
    return format_opening_hours(f"{value[0] // 60}:{value[0] % 60:02d}-{value[1] // 60}:{value[1] % 60:02d}")


def describe_opening_week(hours: dict[str, str] | None) -> str:
    """Horario da semana em uma linha, para o cliente."""
    return _describe_week(_week_hours(hours)).capitalize()


def _describe_week(week: dict[str, tuple[int, int] | None]) -> str:
    return ", ".join(
        f"{label} {_describe_hours(week[key]).lower()}"
        for key, label in (("mon_fri", "segunda a sexta"), ("saturday", "sábado"), ("sunday", "domingo"))
    )


def now_brasilia() -> datetime:
    return datetime.now(BRASILIA_TZ)


def to_brasilia(dt: datetime) -> datetime:
    """Converte um datetime (ingenuo assumido como UTC ou aware) para America/Sao_Paulo."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BRASILIA_TZ)


def current_greeting(now: datetime | None = None) -> str:
    """Cumprimento certo para a hora de Brasilia. A madrugada ainda e "boa noite"."""
    hour = (to_brasilia(now) if now is not None else now_brasilia()).hour
    if 5 <= hour < 12:
        return "bom dia"
    return "boa tarde" if 12 <= hour < 18 else "boa noite"


# So o cumprimento que abre a resposta: "Bom dia!", "Olá, Ana! Bom dia, ..."
_OPENING_GREETING = re.compile(
    r"^(\s*(?i:(?:oi|ol[áa])(?:,?\s+\w+)?[,!.]?\s+)?)((?i:bom dia|boa tarde|boa noite))(?=\s*(?:[,!.?]|$)|\s+[A-ZÀ-Ý])"
)


def correct_greeting(text: str, now: datetime | None = None) -> str:
    """Troca o cumprimento de abertura pelo da hora atual, quando a IA repetiu o do cliente."""

    def right(match: re.Match[str]) -> str:
        greeting = current_greeting(now)
        return match[1] + (greeting.capitalize() if match[2][0].isupper() else greeting)

    return _OPENING_GREETING.sub(right, text, count=1)


def normalize_wall_time_to_utc_slot(dt: datetime) -> datetime:
    """A agenda guarda a hora do relogio da loja. Aqui um horario com fuso vira essa hora."""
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


def format_brasilia_clock_context(
    now: datetime | None = None, *, hours: dict[str, str] | None = None
) -> str:
    """Resumo em portugues da data, hora e expediente comercial atual em Brasilia."""
    current = to_brasilia(now) if now is not None else now_brasilia()
    weekday = _WEEKDAYS_PT[current.weekday()]
    week = _week_hours(hours)
    status_txt = "loja fechada no momento (atendimento digital 24h)"
    if is_open_at(current, hours):
        status_txt = "loja aberta agora"
    elif opening := next_opening(current, hours):
        status_txt += f", abre {describe_opening(opening, current)}"
    closed = describe_closed_days(hours)
    return (
        f"Data e hora atual oficial em Brasília (America/Sao_Paulo, UTC-3): "
        f"{weekday}, {current.strftime('%d/%m/%Y às %H:%M')} — {status_txt} "
        f"(horário comercial da loja: {_describe_week(week)}{f'; não abre em: {closed}' if closed else ''}). "
        f"Cumprimento certo para esta hora: {current_greeting(current)}. Use só este, mesmo que o cliente escreva outro."
    )


def validate_store_visit_schedule_brasilia(
    text: str, *, hours: dict[str, str] | None = None
) -> tuple[bool, str | None]:
    """Valida se o horario mencionado para visita/troca na loja cai no expediente de Brasilia."""
    lower = (text or "").lower()
    wanted = resolve_relative_iso_date_brasilia(text)
    if wanted and any(day.isoformat() == wanted for day in closed_days(hours)):
        return False, f"A loja não abre em {date.fromisoformat(wanted):%d/%m}. Escolha outro dia."
    time_m = re.search(r"\b([01]?\d|2[0-3])\s*(?::|h(?:oras?|rs?|s)?(?![a-z]))\s*([0-5]\d)?\b", lower)
    if not time_m:
        return True, None
    minute_of_day = int(time_m.group(1)) * 60 + int(time_m.group(2) or 0)
    if minute_of_day < 12 * 60 and re.search(r"\bda (?:tarde|noite)\b", lower):
        minute_of_day += 12 * 60
    if "domingo" in lower:
        key, label = "sunday", "aos domingos"
    elif "sábado" in lower or "sabado" in lower:
        key, label = "saturday", "aos sábados"
    else:
        key, label = "mon_fri", "de segunda a sexta"
    week = _week_hours(hours)
    day = week[key]
    if day is None or not day[0] <= minute_of_day < day[1]:
        reason = (
            f"A loja não abre {label}."
            if day is None
            else f"O atendimento na loja {label} funciona das {_describe_hours(day)}."
        )
        return False, f"{reason} Horários da loja: {_describe_week(week)} (horário de Brasília)."
    return True, None


def resolve_relative_iso_date_brasilia(text: str, now: datetime | None = None) -> str | None:
    """'hoje', 'amanha' ou uma data viram AAAA-MM-DD, no dia de Brasilia."""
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
