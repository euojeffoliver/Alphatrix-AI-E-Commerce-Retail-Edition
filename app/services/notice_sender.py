"""Envia os avisos automaticos um por vez, com intervalo variado entre eles.

Um aviso de pedido so vira mensagem quando chega a vez dele: assim o que mudou na espera ainda e conferido.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timezone

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import as_utc, utc_now
from app.database.models import NotificationDispatchLog, Order, Reservation
from app.services import notice_pace as pace
from app.services.order_notice_queue import turn_next_into_messages
from app.services.staff_notifications import channel_senders, is_due, may_leave_now, resend
from app.services.store_maintenance import is_friendly_hour

logger = logging.getLogger(__name__)

_IDLE_SECONDS = 1.0
_ERROR_SECONDS = 15.0
_LOOK_AHEAD = 50


def _outdated(db: Session, row: NotificationDispatchLog) -> str | None:
    """Motivo para nao enviar mais, quando a situacao mudou enquanto o aviso esperava."""
    if row.event_type in {"reservation_expiring", "reservation_pickup_reminder"}:
        reservation = db.scalar(select(Reservation).where(Reservation.reservation_code == row.reference_code))
        if reservation is None or reservation.status != "active":
            return "Não precisou sair: a reserva já foi concluída ou cancelada."
        if reservation.expires_at is not None and as_utc(reservation.expires_at) <= utc_now():
            return "Não saiu a tempo: a reserva já venceu."
        return None
    if row.event_type not in {"courier", "order_pay_reminder"}:
        return None
    order = db.scalar(select(Order).where(Order.order_number == row.reference_code))
    if order is None:
        return None
    if row.event_type == "courier":
        over = order.status in {"cancelled", "delivered"} or order.payment_status == "refunded"
        return "Não precisou sair: o pedido já foi entregue, cancelado ou estornado." if over else None
    waiting = order.status == "pending" and order.payment_status == "pending"
    return None if waiting else "Não precisou sair: o pedido já foi pago ou cancelado."


def _next_message(db: Session, settings: Settings) -> NotificationDispatchLog | None:
    """O primeiro da fila que ja pode sair e ainda faz sentido."""
    rows = db.scalars(
        select(NotificationDispatchLog)
        .where(pace.in_line(), may_leave_now(db, settings))
        .order_by(*pace.first_in_line())
        .limit(_LOOK_AHEAD)
        .execution_options(populate_existing=True)
    ).all()
    now = datetime.now(timezone.utc)
    for row in rows:
        if not is_due(row, now) or (row.event_type in pace.MARKETING and not is_friendly_hour()):
            continue
        if (reason := _outdated(db, row)) is None:
            return row
        db.execute(
            update(NotificationDispatchLog)
            .where(NotificationDispatchLog.id == row.id, NotificationDispatchLog.status == "pending_retry")
            .values(status="logged_only", error_message=reason)
        )
        db.commit()
    return None


def send_next_notice(
    db: Session, settings: Settings, *, transport: httpx.BaseTransport | None = None
) -> float:
    """Envia no maximo um aviso. Devolve em quantos segundos vale a pena olhar de novo."""
    if (left := pace.seconds_to_next(db, settings)) > 0:
        return min(left, _IDLE_SECONDS)
    row = _next_message(db, settings)
    if row is None or row.event_type in pace.MARKETING:
        # Pedido passa na frente de propaganda; sem WhatsApp ligado, vira registro e segue para o proximo
        for _ in range(_LOOK_AHEAD):
            if not turn_next_into_messages(db, settings, wuzapi_transport=transport):
                break
            if (found := _next_message(db, settings)) is not None and found.event_type not in pace.MARKETING:
                row = found
                break
    if row is None:
        db.commit()
        return _IDLE_SECONDS
    if not pace.take_slot(db, settings):
        return _IDLE_SECONDS
    resend(db, row, channel_senders(db, settings, wuzapi_transport=transport))
    pace.restart_gap(db, settings)
    return min(pace.seconds_to_next(db, settings), _IDLE_SECONDS)


class NoticeSender:
    """Linha de execucao propria: uma tarefa demorada da loja nao segura os avisos, nem o contrario."""

    def __init__(self, session_factory: Callable[[], Session], settings: Settings) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="avisos", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # Um envio pela metade termina; se a loja cair antes, ele fica marcado como duvida
        self._thread.join(timeout=10)

    def _run(self) -> None:
        wait = _IDLE_SECONDS
        while not self._stop.wait(wait):
            try:
                with self._session_factory() as db:
                    wait = send_next_notice(db, self._settings)
            except Exception as exc:
                # Sem isto um erro calaria todos os avisos ate reiniciar a loja
                logger.warning("Fila de avisos parou por um instante (%s)", type(exc).__name__)
                wait = _ERROR_SECONDS
