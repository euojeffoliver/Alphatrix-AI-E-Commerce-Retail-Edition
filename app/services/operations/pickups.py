"""Reserva para retirada na loja: baixa no balcao, lembrete, aviso de vencimento e troca de opcao."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
import logging
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import Customer, Order, Product, Reservation, User
from app.exceptions import AlphatrixBaseError, DomainValidationError, ResourceNotFoundError
from app.services import mercadopago_service, rbac_service, store_config_service
from app.services.operations.reservations import (
    DELIVERY,
    PICKUP,
    _can_view_unmasked_reservation_pii,
    _has_phone,
    _serialize_reservation_lookup,
    check_reservation_limit,
    claim_reservation,
    expire_overdue_reservations,
    get_configured_reservation_ttl_minutes,
    hold_stock,
    pickup_expires_at,
    reservation_price,
    tell_sales_team,
    write_reservation_order,
)
from app.services.pricing_service import OrderPricing
from app.services.staff_notifications import notify_customer
from app.services.task_claims import claim_task
from app.timezone_utils import now_brasilia, to_brasilia

logger = logging.getLogger(__name__)

# O mesmo nome do checkout, para o relatorio somar tudo junto
PICKUP_PAYMENTS = {"pickup_pix": "Pix", "pickup_card": "Cartão", "pickup_cash": "Dinheiro"}
_EXPIRED_NOTICE_WINDOW = timedelta(days=2)


def _find(db: Session, code: str, *, lock: bool = False) -> Reservation:
    query = select(Reservation).where(Reservation.reservation_code == code.strip().upper())
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    reservation = db.scalar(query)
    if reservation is None:
        raise ResourceNotFoundError("Não encontramos essa reserva. Confira o código, que começa com RES-.")
    return reservation


# Balcao


def check_reservation_at_counter(db: Session, code: str) -> dict[str, Any]:
    """O que o balcao faz com esta reserva. `order_number` preenchido: ela ja virou pedido."""
    expire_overdue_reservations(db, commit=True)
    reservation = _find(db, code)
    order = db.get(Order, reservation.order_id) if reservation.order_id else None
    ready = reservation.status == "active" and reservation.fulfillment == PICKUP
    if ready:
        verdict, message = "charge", "Cobrar antes de entregar."
    elif reservation.status == "active":
        verdict, message = "stop", "Esta reserva é para receber em casa e ainda não foi paga. Não entregar."
    elif reservation.status == "expired":
        verdict, message = "stop", "Esta reserva venceu, e o produto voltou ao estoque. Não entregar."
    else:
        verdict, message = "stop", "Esta reserva não está mais ativa. Não entregar."
    product = db.get(Product, reservation.product_id)
    total = reservation_price(reservation, product) * int(reservation.quantity)
    return {
        "verdict": verdict,
        "message": message,
        "order_number": order.order_number if order else None,
        "reservation": {
            "code": reservation.reservation_code,
            "can_hand_over": ready,
            "pickup_until": f"{to_brasilia(reservation.expires_at):%d/%m/%Y}" if ready else None,
            "payments": [{"value": value, "label": label} for value, label in PICKUP_PAYMENTS.items()],
            "planned_payment": reservation.payment_method,
        },
        "order": {
            "customer_name": reservation.customer_name,
            "customer_phone": reservation.customer_phone,
            "total_amount": float(total),
            "items": [{"quantity": int(reservation.quantity), "name": product.name if product else "Produto"}],
        },
    }


def waiting_reservations(db: Session) -> list[dict[str, Any]]:
    expire_overdue_reservations(db, commit=True)
    rows = db.scalars(
        select(Reservation)
        .options(joinedload(Reservation.product))
        .where(Reservation.status == "active", Reservation.fulfillment == PICKUP)
        .order_by(Reservation.expires_at, Reservation.id)
    ).all()
    return [
        {
            "code": row.reservation_code,
            "kind": "Reserva",
            "customer_name": row.customer_name,
            "items": [f"{int(row.quantity)}x {_product_name(row)}"],
            "total_amount": float(reservation_price(row, row.product) * int(row.quantity)),
            "to_charge": True,
            "until": f"{to_brasilia(row.expires_at):%d/%m/%Y}" if row.expires_at else None,
        }
        for row in rows
    ]


def _counter_customer(db: Session, reservation: Reservation) -> Customer:
    """O cadastro da conta ou, para quem reservou pelo WhatsApp sem conta, o do telefone."""
    if reservation.user_id is not None:
        known = Customer.user_id == reservation.user_id
    else:
        known = Customer.user_id.is_(None) & (Customer.phone == (reservation.customer_phone or ""))
    found = db.scalar(select(Customer).where(known).order_by(Customer.id).limit(1))
    if found is None:
        found = Customer(
            user_id=reservation.user_id,
            name=reservation.customer_name or "Cliente",
            phone=reservation.customer_phone,
        )
        db.add(found)
        db.flush()
    return found


def hand_over_reservation(
    db: Session, code: str, *, payment_method: str, actor: User, audit: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Pago e retirado: a reserva vira um pedido entregue, e so entao conta como venda."""
    if payment_method not in PICKUP_PAYMENTS:
        raise DomainValidationError("Escolha como o cliente pagou.")
    expire_overdue_reservations(db, commit=True)
    reservation = _find(db, code, lock=True)
    if reservation.status != "active" or reservation.fulfillment != PICKUP:
        db.rollback()
        raise DomainValidationError(check_reservation_at_counter(db, code)["message"])
    product = db.get(Product, reservation.product_id)
    assert product is not None  # o banco nao deixa apagar produto com reserva
    subtotal = reservation_price(reservation, product) * int(reservation.quantity)
    name, phone = reservation.customer_name or "Cliente", reservation.customer_phone
    customer = _counter_customer(db, reservation)
    claim_reservation(db, reservation, product, status="completed", user_id=reservation.user_id)
    address = (store_config_service.get_store_settings_snapshot(db).get("address") or "").strip()
    order = write_reservation_order(
        db,
        reservation,
        product,
        customer=customer,
        name=name,
        phone=phone,
        pricing=OrderPricing(subtotal=subtotal, discount=Decimal("0"), shipping_fee=Decimal("0"), coupon_code=None),
        user_id=reservation.user_id,
        status="delivered",
        delivered_at=utc_now(),
        shipping_address=f"Retirada na loja — {address}" if address else "Retirada presencial na loja",
        payment_method=payment_method,
        payment_status="pay_on_pickup",
        notes=f"Retirada na loja | Cliente: {name} | Reserva {reservation.reservation_code}",
    )
    record_audit_log(
        db,
        action="order.status_updated",
        entity_type="order",
        entity_id=order.order_number,
        actor_user=actor,
        actor_channel="admin_web",
        before_data={"reservation": reservation.reservation_code, "status": "active"},
        after_data={"status": "delivered", "payment_method": payment_method},
        **(audit or {}),
    )
    db.commit()
    return {
        "reservation_code": reservation.reservation_code,
        "order_number": order.order_number,
        "message": f"Baixa feita. Pedido {order.order_number} registrado como pago e retirado.",
    }


# Avisos ao cliente


def remind_pickups(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> list[str]:
    """Um lembrete na vespera do ultimo dia para retirar. No proprio dia, se a vespera passou sem envio."""
    today = now_brasilia().date()
    rows = db.scalars(
        select(Reservation)
        .options(joinedload(Reservation.product))
        .where(
            Reservation.status == "active",
            Reservation.fulfillment == PICKUP,
            Reservation.customer_phone.is_not(None),
            Reservation.expires_at > utc_now(),
            Reservation.expires_at < utc_now() + timedelta(days=2),
        )
        .order_by(Reservation.id)
    ).all()
    sent = []
    for reservation in rows:
        last_day = to_brasilia(reservation.expires_at).date()
        # Quem acabou de reservar ja sabe o prazo
        if last_day > today + timedelta(days=1) or to_brasilia(reservation.created_at).date() >= today:
            continue
        # Trocar de opcao muda o prazo, e o novo dia tem o seu lembrete
        if not claim_task(db, f"pickup_reminder:{reservation.reservation_code}:{last_day}"):
            continue
        store = store_config_service.get_store_settings_snapshot(db)
        when = "hoje" if last_day == today else "amanhã"
        lines = [
            f"Sua reserva espera por você até {when}, {last_day:%d/%m/%Y}.",
            "",
            f"Código: {reservation.reservation_code}",
            f"Produto: {reservation.quantity}x {_product_name(reservation)}",
            *([f"Endereço: {address}"] if (address := (store.get("address") or "").strip()) else []),
            "",
            "Você paga na loja, quando vier buscar. Depois desse dia, o produto volta ao estoque.",
        ]
        _tell(db, settings, reservation, "reservation_pickup_reminder", lines, wuzapi_transport)
        sent.append(reservation.reservation_code)
    return sent


def tell_expired_pickups(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> list[str]:
    """Quem nao foi buscar fica sabendo que o produto voltou ao estoque."""
    now = utc_now()
    rows = db.scalars(
        select(Reservation)
        .options(joinedload(Reservation.product))
        .where(
            Reservation.status == "expired",
            Reservation.fulfillment == PICKUP,
            Reservation.customer_phone.is_not(None),
            Reservation.expires_at <= now,
            Reservation.expires_at > now - _EXPIRED_NOTICE_WINDOW,
        )
        .order_by(Reservation.id)
    ).all()
    told = []
    for reservation in rows:
        if not claim_task(db, f"pickup_expired:{reservation.reservation_code}"):
            continue
        lines = [
            "O prazo para retirar sua reserva terminou, e o produto voltou ao estoque.",
            "",
            f"Código: {reservation.reservation_code}",
            f"Produto: {reservation.quantity}x {_product_name(reservation)}",
            "",
            "Ainda quer? É só responder aqui que a gente confere o estoque.",
        ]
        _tell(db, settings, reservation, "reservation_pickup_expired", lines, wuzapi_transport)
        told.append(reservation.reservation_code)
    return told


def _product_name(reservation: Reservation) -> str:
    return " ".join(reservation.product.name.split()) if reservation.product else "Produto"


def _tell(
    db: Session,
    settings: Settings,
    reservation: Reservation,
    event_type: str,
    lines: list[str],
    wuzapi_transport: httpx.BaseTransport | None,
) -> None:
    notify_customer(
        db,
        settings,
        phone=reservation.customer_phone or "",
        name=reservation.customer_name,
        event_type=event_type,
        reference_code=reservation.reservation_code,
        message="\n".join(lines),
        wuzapi_transport=wuzapi_transport,
    )


# O cliente mudou de ideia


def change_reservation(
    db: Session,
    *,
    reservation_code: str,
    fulfillment: str,
    user: User | None = None,
    session_id: str | None = None,
    sender_phone: str | None = None,
    settings: Any = None,
    wuzapi_transport: Any = None,
    mp_transport: Any = None,
) -> dict[str, Any]:
    """Troca entre retirar e receber em casa na mesma reserva, sem soltar o produto. So o dono, antes de pagar.

    `sender_phone` so pode vir do WhatsApp, onde o numero e de quem escreveu.
    """
    if fulfillment not in {PICKUP, DELIVERY}:
        raise DomainValidationError("Escolha entre retirar na loja e receber em casa.")
    settings = settings or get_settings()
    expire_overdue_reservations(db, commit=True)
    reservation = _find(db, reservation_code)
    is_owner = (
        (session_id and reservation.session_id == session_id)
        or (sender_phone and _has_phone(reservation, sender_phone))
        or _can_view_unmasked_reservation_pii(db, reservation, user)
    )
    if not is_owner:
        raise ResourceNotFoundError("Não encontramos essa reserva nesta conversa. Fale pelo número ou conta que reservou.")
    if fulfillment == (reservation.fulfillment or DELIVERY) and reservation.status in {"active", "converted"}:
        return {**_serialize_reservation_lookup(db, reservation), "changed": False}

    product = db.get(Product, reservation.product_id)
    assert product is not None
    if reservation.status == "converted" and reservation.order_id:
        _reopen_unpaid(db, settings, reservation, product, wuzapi_transport=wuzapi_transport, mp_transport=mp_transport)
    if reservation.status != "active":
        raise DomainValidationError("Esta reserva já foi encerrada. Posso fazer outra para você.")

    # Conta desde o comeco: trocar varias vezes nao segura o produto para sempre
    last_moment = pickup_expires_at(db, reservation.created_at)
    if fulfillment == PICKUP:
        if last_moment <= utc_now():
            raise DomainValidationError("O prazo para retirar esta reserva já passou. Posso fazer outra para você.")
        owner_id = reservation.user_id or (user.id if user and not rbac_service.is_panel_role(user.role) else None)
        check_reservation_limit(
            db,
            phone=reservation.customer_phone,
            session_id=reservation.session_id,
            user_id=owner_id,
            pickup=True,
            ignore=reservation.id,
        )
        expires_at = last_moment
    else:
        minutes = timedelta(minutes=get_configured_reservation_ttl_minutes(db))
        owner_id, expires_at = reservation.user_id, min(utc_now() + minutes, last_moment + minutes)
    moved = db.execute(
        update(Reservation)
        .where(Reservation.id == reservation.id, Reservation.status == "active")
        .values(fulfillment=fulfillment, expires_at=expires_at, user_id=owner_id)
    )
    if moved.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Esta reserva mudou agora há pouco. Tente de novo.")
    db.commit()
    db.refresh(reservation)
    told = tell_sales_team(
        db, product, reservation, changed=True, settings=settings, wuzapi_transport=wuzapi_transport
    )
    return {**_serialize_reservation_lookup(db, reservation), "changed": True, "staff_notification": told}


def _reopen_unpaid(
    db: Session, settings: Any, reservation: Reservation, product: Product, *, wuzapi_transport: Any, mp_transport: Any
) -> None:
    """O link de pagamento ja estava aberto: confere se pagou, fecha o link e separa o produto de novo."""
    order = db.get(Order, reservation.order_id)
    assert order is not None
    _ask_mercadopago(
        db,
        lambda: mercadopago_service.sync_order_payment(
            db, settings, order=order, wuzapi_transport=wuzapi_transport, mp_transport=mp_transport
        ),
    )
    db.refresh(order)
    if order.payment_status == "paid":
        raise DomainValidationError(f"Esta reserva já foi paga, no pedido {order.order_number}.")
    _ask_mercadopago(
        db, lambda: mercadopago_service.close_order_preference(db, settings, order=order, transport=mp_transport)
    )
    cancelled = mercadopago_service.cancel_unpaid_order(
        db,
        order.id,
        tx_detail="reservation_changed",
        audit_action="order.reservation_changed",
        actor_channel="chat",
    )
    if cancelled is None:
        raise DomainValidationError(
            "O pagamento desta reserva já está em andamento. Para trocar, espere ele vencer ou fale com a loja."
        )
    hold_stock(db, product, int(reservation.quantity))
    back = db.execute(
        update(Reservation)
        .where(Reservation.id == reservation.id, Reservation.status == "expired")
        .values(status="active", order_id=None)
    )
    if back.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Esta reserva mudou agora há pouco. Tente de novo.")
    db.commit()
    db.refresh(reservation)


def _ask_mercadopago(db: Session, ask: Callable[[], None]) -> None:
    """Sem resposta do Mercado Pago a troca continua: se o cliente pagar mesmo assim, a conciliacao avisa a equipe."""
    try:
        ask()
    except (AlphatrixBaseError, httpx.HTTPError, ValueError) as exc:
        db.rollback()
        logger.warning("Nao foi possivel conferir o pagamento da reserva (%s)", type(exc).__name__)
