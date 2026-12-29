"""Calendario proprio de recebimentos: semana, horarios bloqueados e agendamentos."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import Delivery
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.services.operations.common import (
    DELIVERY_CLOSE_HOUR,
    DELIVERY_OPEN_HOUR,
    DELIVERY_SLOT_DURATION_MINUTES,
    _acquire_pg_delivery_advisory_lock,
    _ensure_utc,
    acquire_delivery_day_lock,
)
from app.services.operations.deliveries import (
    _find_conflicting_deliveries,
    _validate_delivery_window,
)

_ACTIVE = ("scheduled", "rescheduled", "in_transit")


def week_view(db: Session, *, day: date) -> dict[str, Any]:
    """Sete dias a partir da segunda-feira da semana de `day`, em janelas fixas de 2 horas."""
    monday = day - timedelta(days=day.weekday())
    # A agenda grava o horario de parede de Brasilia com fuso UTC (ver normalize_wall_time_to_utc_slot)
    start = datetime.combine(monday, time.min, tzinfo=timezone.utc)
    rows = db.scalars(
        select(Delivery)
        .where(
            Delivery.status.in_((*_ACTIVE, "delivered")),
            Delivery.scheduled_start >= start,
            Delivery.scheduled_start < start + timedelta(days=7),
        )
        .order_by(Delivery.scheduled_start)
    ).all()
    hours = range(DELIVERY_OPEN_HOUR, DELIVERY_CLOSE_HOUR, DELIVERY_SLOT_DURATION_MINUTES // 60)
    return {
        "week_start": monday.isoformat(),
        "hours": [f"{hour:02d}:00" for hour in hours],
        "days": [
            {
                "date": current.isoformat(),
                "events": [
                    {
                        "id": d.id,
                        "kind": d.kind,
                        "start": _ensure_utc(d.scheduled_start).strftime("%H:%M"),
                        "end": _ensure_utc(d.scheduled_end).strftime("%H:%M"),
                        "status": d.status,
                        "notes": d.notes,
                    }
                    for d in rows
                    if _ensure_utc(d.scheduled_start).date() == current
                ],
            }
            for current in (monday + timedelta(days=offset) for offset in range(7))
        ],
    }


def block_slot(db: Session, *, start: datetime, reason: str | None) -> Delivery:
    """Fecha um horario. Usa a mesma trava das entregas, entao ninguem agenda por cima."""
    start_utc, end_utc = _validate_delivery_window(start)
    day_key = start_utc.date().isoformat()
    with acquire_delivery_day_lock(day_key):
        _acquire_pg_delivery_advisory_lock(db, day_key)
        if _find_conflicting_deliveries(
            db, requested_start=start_utc, requested_end=end_utc, for_update=True
        ):
            raise DomainValidationError("Já existe um agendamento ou bloqueio nesse horário.")
        block = Delivery(
            kind="block",
            scheduled_start=start_utc,
            scheduled_end=end_utc,
            status="scheduled",
            address="Horário bloqueado pela loja",
            notes=" ".join((reason or "").split())[:200] or None,
        )
        db.add(block)
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise DomainValidationError("Já existe um agendamento ou bloqueio nesse horário.") from exc
    return block


def unblock_slot(db: Session, *, block_id: int) -> None:
    block = db.get(Delivery, block_id)
    if block is None or block.kind != "block":
        raise ResourceNotFoundError("Bloqueio não encontrado.")
    db.delete(block)
    db.commit()
