"""Aceite de lembretes por WhatsApp (LGPD): desligado por padrao e facil de cancelar."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.base import utc_now
from app.database.models import Customer, User
from app.services.operations.common import _phone_matches

_STOP_WORDS = {"sair", "parar", "cancelar lembretes"}


def has_consent(db: Session, *, user_id: int) -> bool:
    return (
        db.scalar(select(Customer.marketing_opt_in_at).where(Customer.user_id == user_id)) is not None
    )


def set_consent(db: Session, *, user: User, accept: bool) -> bool:
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is None:
        customer = Customer(user_id=user.id, name=user.full_name, email=user.email)
        db.add(customer)
    if accept != (customer.marketing_opt_in_at is not None):
        customer.marketing_opt_in_at = utc_now() if accept else None
    db.commit()
    return accept


def is_stop_request(text: str) -> bool:
    return text.strip().strip(".!").lower() in _STOP_WORDS


def revoke_by_phone(db: Session, phone: str) -> int:
    """Cliente respondeu SAIR no WhatsApp. Nao faz commit."""
    revoked = 0
    for customer in db.scalars(select(Customer).where(Customer.marketing_opt_in_at.is_not(None))):
        if _phone_matches(customer.phone, phone):
            customer.marketing_opt_in_at = None
            revoked += 1
    return revoked
