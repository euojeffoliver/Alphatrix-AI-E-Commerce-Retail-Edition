"""Trocas: confere a compra e abre o protocolo."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.database.models import ExchangeRequest, Order, OrderItem, User
from app.exceptions import DomainValidationError
from app.services import rbac_service
from app.services.operations.common import (
    _ensure_utc,
    _extract_order_note_field,
    _fold_plain_text,
    _meaningful_name_tokens,
    _normalize_phone_digits,
    _phone_matches,
)
from app.services.staff_notifications import (
    build_stock_exchange_message,
    dispatch_staff_notification,
)
from app.timezone_utils import now_brasilia


_GENERIC_BUYER = "cliente do whatsapp"
_DEFAULT_DEFECT = "Solicitação de troca para perícia presencial na loja"


def _refuse(message: str, error: str, **details: Any) -> DomainValidationError:
    return DomainValidationError(message, details={"verification_error": error, **details})


def _find_eligible_order(db: Session, *, order_id: int | None, order_number: str) -> Order:
    """Pedido que existe, foi pago e nao foi cancelado."""
    stmt = select(Order).options(
        joinedload(Order.items), joinedload(Order.customer), joinedload(Order.user)
    )
    if order_id is not None:
        stmt = stmt.where(Order.id == order_id)
    else:
        stmt = stmt.where(Order.order_number == order_number)
    order = db.scalars(stmt).unique().first()
    if order is None:
        raise _refuse(
            f"Não encontramos o pedido '{order_number or order_id}' no sistema. "
            "Só é possível solicitar troca para uma compra real registrada na loja.",
            "order_not_found",
            order_number=order_number or None,
        )
    if order.status == "cancelled" or order.payment_status in {"pending", "failed", "refunded"}:
        raise _refuse(
            f"O pedido '{order.order_number}' está cancelado ou sem pagamento confirmado, "
            "portanto não está elegível para troca.",
            "order_not_eligible",
            order_number=order.order_number,
            order_status=order.status,
            payment_status=order.payment_status,
        )
    return order


def _check_account(db: Session, order: Order, user_id: int | None) -> None:
    if user_id is None or order.user_id is None or order.user_id == user_id:
        return
    actor = db.get(User, user_id)
    if actor is None or not rbac_service.is_admin_role(actor.role):
        raise _refuse(
            f"Os dados da conta logada não conferem com o titular do pedido '{order.order_number}'.",
            "buyer_account_mismatch",
        )


def _stored_contacts(order: Order) -> tuple[list[str], list[str]]:
    """Nomes e telefones do comprador: do cadastro e das observacoes do pedido."""
    names = [
        order.customer.name if order.customer else None,
        order.user.full_name if order.user else None,
        _extract_order_note_field(order.notes, "Cliente"),
    ]
    phones = [
        order.customer.phone if order.customer else None,
        _extract_order_note_field(order.notes, "Telefone"),
    ]
    return (
        [name for name in names if (name or "").strip()],
        [phone for phone in phones if len(_normalize_phone_digits(phone)) >= 8],
    )


def _check_buyer(order: Order, name: str, phone: str, stored_names: list[str], stored_phones: list[str]) -> None:
    """Compara o que o cliente informou com o comprador do pedido."""
    if phone and stored_phones and not any(_phone_matches(phone, stored) for stored in stored_phones):
        raise _refuse(
            f"O telefone informado não confere com o comprador registrado no pedido '{order.order_number}'.",
            "buyer_phone_mismatch",
        )

    named = bool(name) and name.lower() != _GENERIC_BUYER
    supplied = _meaningful_name_tokens(name) if named else set()
    stored = {token for stored_name in stored_names for token in _meaningful_name_tokens(stored_name)}
    if supplied & stored:
        return
    if not stored_phones:
        # Sem telefone no pedido, o nome e o unico dado para conferir
        if named:
            raise _refuse(
                f"Os dados do comprador não conferem com o titular do pedido '{order.order_number}'.",
                "buyer_identity_mismatch",
            )
    elif supplied and stored:
        raise _refuse(
            f"O nome informado não confere com o comprador do pedido '{order.order_number}'.",
            "buyer_name_mismatch",
        )


def _match_item(items: list[OrderItem], product_id: int | None, description: str) -> OrderItem | None:
    """Item pelo produto, pelo codigo citado no texto ou pelo nome com mais palavras em comum."""
    if product_id is not None:
        by_id = next((item for item in items if item.product_id == product_id), None)
        if by_id is not None:
            return by_id
    if not description:
        return None
    lowered = description.lower()
    by_sku = next(
        (item for item in items if item.product_sku and item.product_sku.lower() in lowered), None
    )
    if by_sku is not None:
        return by_sku

    def words(text: str) -> set[str]:
        return {word for word in _fold_plain_text(text).split() if len(word) >= 3}

    wanted = words(description)
    best = max(items, key=lambda item: len(wanted & words(item.product_name)))
    return best if wanted & words(best.product_name) else None


def _choose_item(order: Order, product_id: int | None, description: str) -> OrderItem:
    items = list(order.items or [])
    if not items:
        raise _refuse(
            f"O pedido '{order.order_number}' não possui itens registrados para troca.", "order_has_no_items"
        )
    item = _match_item(items, product_id, description)
    if item is not None:
        return item
    label = ", ".join(f"{it.product_name} ({it.product_sku})" for it in items)
    if product_id is not None or description:
        raise _refuse(
            f"O produto informado não faz parte do pedido '{order.order_number}'. Itens da compra: {label}.",
            "product_not_in_order",
        )
    if len(items) > 1:
        raise _refuse(
            f"O pedido '{order.order_number}' possui mais de um item ({label}). "
            "Informe qual item deseja trocar.",
            "product_selection_required",
        )
    return items[0]


def verify_purchase_for_exchange_logic(
    db: Session,
    *,
    order_number: str | None = None,
    order_id: int | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    product_id: int | None = None,
    product_description: str | None = None,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Valida se o pedido existe, foi pago/confirmado, pertence ao comprador e contem o produto."""
    cleaned_number = (order_number or "").strip().upper()
    if order_id is None and not cleaned_number:
        raise _refuse(
            "Para solicitar uma troca, informe o número do pedido da compra.", "order_number_required"
        )
    name = (customer_name or "").strip()
    phone = (customer_phone or "").strip()

    order = _find_eligible_order(db, order_id=order_id, order_number=cleaned_number)
    _check_account(db, order, user_id)
    stored_names, stored_phones = _stored_contacts(order)
    _check_buyer(order, name, phone, stored_names, stored_phones)
    item = _choose_item(order, product_id, (product_description or "").strip())
    return {
        "verified": True,
        "order_id": order.id,
        "order_number": order.order_number,
        "order_status": order.status,
        "payment_status": order.payment_status,
        "payment_method": order.payment_method,
        "customer_id": order.customer_id,
        "buyer_name": stored_names[0] if stored_names else (name or "Cliente"),
        "buyer_phone": stored_phones[0] if stored_phones else (phone or None),
        "product_id": item.product_id,
        "product_name": item.product_name,
        "product_sku": item.product_sku,
        "product_description": f"{item.product_name} ({item.product_sku})",
    }


def _exchange_notes(
    *, order_number: str, name: str, phone: str | None, payment: str, notes: str | None
) -> str:
    parts = [f"Pedido: {order_number}", f"Cliente: {name}"]
    if phone:
        parts.append(f"Telefone: {phone}")
    if payment:
        parts.append(f"Pagamento: {payment}")
    parts.append("Perícia presencial: levar produto na embalagem sem marcas de uso + Nota Fiscal")
    if notes and notes.strip():
        parts.append(f"Obs: {notes.strip()}")
    return " | ".join(parts)


def _already_registered(
    db: Session, *, idempotency_key: str | None, defect: str, notes: str
) -> ExchangeRequest | None:
    """Mesma chave ou, sem chave, o mesmo pedido de troca feito no ultimo minuto."""
    if idempotency_key:
        return db.scalar(select(ExchangeRequest).where(ExchangeRequest.idempotency_key == idempotency_key))
    recent_cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)
    candidate = db.scalar(
        select(ExchangeRequest)
        .where(
            ExchangeRequest.status == "open",
            ExchangeRequest.defect_description == defect,
            ExchangeRequest.notes == notes,
        )
        .order_by(ExchangeRequest.id.desc())
    )
    if candidate is None or _ensure_utc(candidate.created_at) < recent_cutoff:
        return None
    return candidate


def _exchange_payload(
    exchange: ExchangeRequest,
    *,
    order_number: str,
    name: str | None,
    phone: str | None,
    payment: str | None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "exchange_request_id": exchange.id,
        "protocol": exchange.protocol,
        "order_number": order_number,
        "customer_name": name,
        "customer_phone": phone,
        "payment_method": payment,
        "product_id": exchange.product_id,
        "product_description": exchange.product_description,
        "reason": exchange.reason,
        "defect_description": exchange.defect_description,
        "status": exchange.status,
        "requires_human_review": exchange.requires_human_review,
        "notes": exchange.notes,
        **extra,
    }


def register_exchange_request_logic(
    db: Session,
    *,
    reason: str,
    defect_description: str = _DEFAULT_DEFECT,
    product_id: int | None = None,
    product_description: str | None = None,
    order_id: int | None = None,
    order_number: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    payment_method: str | None = None,
    preferred_schedule: str | None = None,
    has_photo: bool = False,
    customer_id: int | None = None,
    user_id: int | None = None,
    notes: str | None = None,
    idempotency_key: str | None = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Abre um pedido de troca. Sem uma compra de verdade, nao abre.

    A IA so registra: quem aprova a troca e uma pessoa, com o produto na mao.
    """
    defect = (defect_description or "").strip()
    if len(defect) < 5:
        defect = _DEFAULT_DEFECT
    verified = verify_purchase_for_exchange_logic(
        db,
        order_number=order_number,
        order_id=order_id,
        customer_name=customer_name,
        customer_phone=customer_phone,
        product_id=product_id,
        product_description=product_description,
        user_id=user_id,
    )
    number = verified["order_number"]
    given_name = (customer_name or "").strip()
    given_payment = (payment_method or "").strip()
    name = given_name or verified["buyer_name"]
    phone = (customer_phone or "").strip() or verified["buyer_phone"]
    payment = given_payment or verified["payment_method"] or "Não informado"
    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    combined_notes = _exchange_notes(
        order_number=number, name=name, phone=phone, payment=given_payment, notes=notes
    )

    existing = _already_registered(db, idempotency_key=cleaned_idem, defect=defect, notes=combined_notes)
    if existing is not None:
        return _exchange_payload(
            existing,
            order_number=number,
            name=given_name or None,
            phone=phone,
            payment=given_payment or None,
            idempotent_replay=True,
            staff_notification={"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
        )

    exchange = ExchangeRequest(
        protocol=f"EXC-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}",
        order_id=verified["order_id"],
        product_id=verified["product_id"],
        customer_id=verified["customer_id"] if customer_id is None else customer_id,
        product_description=verified["product_description"],
        reason=(reason or "Solicitação de troca").strip()[:120],
        defect_description=defect,
        status="open",
        requires_human_review=True,
        notes=combined_notes,
        idempotency_key=cleaned_idem,
    )
    db.add(exchange)
    db.commit()
    db.refresh(exchange)

    message = build_stock_exchange_message(
        customer_name=name,
        customer_phone=phone,
        product_label=exchange.product_description or "produto informado no pedido",
        order_number=number,
        payment_method=payment,
        defect_description=defect,
        protocol=exchange.protocol,
        preferred_schedule=preferred_schedule,
        has_photo=has_photo,
    )
    staff_notif = dispatch_staff_notification(
        department="estoque",
        event_type="exchange",
        message=message,
        reference_code=exchange.protocol,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
    )
    return _exchange_payload(
        exchange, order_number=number, name=name, phone=phone, payment=payment, staff_notification=staff_notif
    )
