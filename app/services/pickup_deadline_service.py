"""Prazo e limite de pedidos para pagar na retirada. Sem eles, quem some segura o estoque."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session

from app.database.models import Order, Reservation, User
from app.exceptions import DomainValidationError
from app.services import opening_hours
from app.services.panel_settings_service import get_panel_setting
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import next_opening, now_brasilia

PICKUP_DEADLINE_KEY = "pickup_deadline"
PICKUP_DEADLINE_DEFAULTS: dict[str, Any] = {"days": 3, "max_open": 2}


def pickup_limit(db: Session) -> int:
    return int(get_panel_setting(db, PICKUP_DEADLINE_KEY, PICKUP_DEADLINE_DEFAULTS)["max_open"])


def pickup_deadline_from_today(db: Session, start: datetime | None = None) -> date:
    """Ultimo dia para buscar. Conta de quando a loja pode preparar e nunca termina em dia fechado.

    `start` conta de outro momento, no horario de Brasilia.
    """
    days = int(get_panel_setting(db, PICKUP_DEADLINE_KEY, PICKUP_DEADLINE_DEFAULTS)["days"])
    hours, now = get_store_settings_snapshot(db).get("business_hours"), start or now_brasilia()
    opening = None if opening_hours.is_open(hours, now) else next_opening(now, hours)
    return opening_hours.next_open_day(hours, (opening or now).date() + timedelta(days=days))


def _accounts_of(customer: User) -> ColumnElement[bool]:
    """So soma contas com o numero confirmado: digitar o WhatsApp de outra pessoa nao pode bloquea-la."""
    own = User.id == customer.id
    if not customer.phone or customer.phone_verified_at is None:
        return own
    return own | and_(User.phone == customer.phone, User.phone_verified_at.is_not(None))


def check_open_pickups(db: Session, customer: User, *, lock: bool = False) -> None:
    """Recusa outro pedido sem pagar de quem ja esta no limite, somando as contas do mesmo WhatsApp."""
    if lock:
        # Dois pedidos no mesmo instante: o segundo espera e ja conta o primeiro
        db.scalars(select(User.id).where(_accounts_of(customer)).order_by(User.id).with_for_update()).all()
    limit = pickup_limit(db)
    accounts = select(User.id).where(_accounts_of(customer))
    open_orders = db.scalar(
        select(func.count(Order.id)).where(
            Order.user_id.in_(accounts),
            Order.payment_status == "pay_on_pickup",
            Order.status.not_in(["cancelled", "delivered"]),
        )
    )
    # A reserva feita na conversa prende o estoque do mesmo jeito
    reserved = db.scalar(
        select(func.count(Reservation.id)).where(
            Reservation.user_id.in_(accounts), Reservation.status == "active", Reservation.fulfillment == "pickup"
        )
    )
    open_orders = (open_orders or 0) + (reserved or 0)
    if open_orders >= limit:
        plural = "pedido" if open_orders == 1 else "pedidos"
        raise DomainValidationError(
            f"Você já tem {open_orders} {plural} para pagar na retirada. "
            "Para fazer outro, retire o que está aberto ou fale com a loja.",
            details={"open_orders": open_orders, "limit": limit},
        )
