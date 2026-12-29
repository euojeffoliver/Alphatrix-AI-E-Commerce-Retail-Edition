"""Intervalo entre os avisos automaticos: o WhatsApp bloqueia numero que dispara varias mensagens seguidas.

Vale para a loja inteira, com varios processos: a proxima saida fica no banco. Conversa com cliente e codigo
de acesso nao passam por aqui, porque ha uma pessoa esperando.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import utc_now
from app.database.models import AppSetting, NotificationDispatchLog, PendingOrderNotice
from app.services.panel_settings_service import set_panel_setting
from app.services.task_claims import wait_turn

PACE_KEY = "notice_pace"
# Resposta de conversa que falhou: volta na hora, fora da fila dos avisos
REPLY_DEPARTMENT = "whatsapp_reply"
# Aviso da equipe guardado ate a loja abrir; ainda sem destinatario
WAITING_OPENING = "waiting_opening"
MARKETING = ("abandoned_cart", "repurchase")
# Tem alguem esperando ou um prazo de minutos
_URGENT = ("human_handoff", "human_handoff_reply", "reservation_expiring", "owner_alert")


def is_paced(settings: Settings) -> bool:
    return settings.notice_gap_max_seconds > 0


def in_line():  # noqa: ANN201
    """Avisos gravados que ainda esperam para sair, inclusive os que vao ser tentados de novo."""
    log = NotificationDispatchLog
    return (
        (log.status == "pending_retry") & (log.department != REPLY_DEPARTMENT) & (log.provider != WAITING_OPENING)
    )


def waiting_for_opening():  # noqa: ANN201
    log = NotificationDispatchLog
    return (log.status == "pending_retry") & (log.provider == WAITING_OPENING)


def first_in_line():  # noqa: ANN201
    """Urgente, depois os avisos do dia a dia e por ultimo a propaganda."""
    event = NotificationDispatchLog.event_type
    return case((event.in_(_URGENT), 0), (event.in_(MARKETING), 2), else_=1), NotificationDispatchLog.id


def _seconds_left(db: Session, settings: Settings) -> float:
    row = db.get(AppSetting, PACE_KEY, populate_existing=True)
    if row is None:
        return 0.0
    left = (datetime.fromisoformat(row.value_json["next_at"]) - utc_now()).total_seconds()
    # Relogio do servidor atrasado depois do ultimo envio: nao pode parar a fila por horas
    return left if 0 < left <= settings.notice_gap_max_seconds else 0.0


def _hold(db: Session, settings: Settings) -> None:
    gap = random.uniform(settings.notice_gap_min_seconds, settings.notice_gap_max_seconds)
    set_panel_setting(db, PACE_KEY, {"next_at": (utc_now() + timedelta(seconds=gap)).isoformat()})
    db.commit()


def seconds_to_next(db: Session, settings: Settings) -> float:
    left = _seconds_left(db, settings)
    db.commit()
    return left


def take_slot(db: Session, settings: Settings) -> bool:
    """Reserva a vez de enviar um aviso. Verdadeiro para um processo so. Faz commit."""
    wait_turn(db, PACE_KEY)
    if _seconds_left(db, settings) > 0:
        db.commit()
        return False
    _hold(db, settings)
    return True


def restart_gap(db: Session, settings: Settings) -> None:
    """O intervalo conta do fim do envio, que pode demorar."""
    wait_turn(db, PACE_KEY)
    _hold(db, settings)


def line_summary(db: Session, settings: Settings) -> dict[str, int]:
    """Quantos avisos esperam a vez e em quantos minutos o ultimo deve sair."""
    waiting = int(db.scalar(select(func.count()).select_from(NotificationDispatchLog).where(in_line())) or 0)
    waiting += int(db.scalar(select(func.count()).select_from(PendingOrderNotice)) or 0)
    until_opening = db.scalar(
        select(func.count()).select_from(NotificationDispatchLog).where(waiting_for_opening())
    )
    average = (settings.notice_gap_min_seconds + settings.notice_gap_max_seconds) / 2
    return {"waiting": waiting, "minutes": -int(-waiting * average // 60), "until_opening": int(until_opening or 0)}
