"""A loja esta aberta agora? Vale o horario do painel, com os feriados e dias fechados marcados la."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.config import Settings
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import BRASILIA_TZ, is_open_at, next_opening, now_brasilia, opens_some_day


def is_open(hours: dict[str, Any] | None, now: datetime | None = None) -> bool:
    return is_open_at(now or now_brasilia(), hours)


def next_open_day(hours: dict[str, Any] | None, day: date) -> date:
    """O proprio dia ou, se a loja nao abre nele, o proximo em que ela abre."""
    opening = next_opening(datetime.combine(day, time.min, tzinfo=BRASILIA_TZ) - timedelta(seconds=1), hours)
    return opening.date() if opening else day


def team_is_working(db: Session, settings: Settings | None = None) -> bool:
    """Equipe, entregador e parceiro so recebem mensagem com a loja aberta.

    Quem deixou a semana inteira fechada nao tem abertura para esperar: o aviso sai na hora.
    """
    hours = get_store_settings_snapshot(db, settings=settings).get("business_hours")
    return is_open(hours) or not opens_some_day(hours)
