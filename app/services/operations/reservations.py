"""Reservas feitas na conversa: criacao, prazo, consulta com dados mascarados e pagamento pelo site.

`fulfillment` diz como o cliente recebe: "pickup" retira e paga na loja, com prazo em dias e sem link;
"delivery" paga pelo site em minutos e recebe em casa. O balcao e a troca de opcao ficam em `pickups.py`.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import (
    Customer,
    Inventory,
    NotificationDispatchLog,
    Order,
    OrderItem,
    Product,
    Reservation,
    User,
)
from app.exceptions import (
    AlphatrixBaseError,
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ResourceNotFoundError,
)
from app.logging_config import redact_sensitive_text
from app.schemas.order import is_pickup_address
from app.services import mercadopago_connection, mercadopago_service, rbac_service, store_config_service
from app.services.operations.common import (
    _ensure_utc,
    _extract_order_note_field,
    _mask_name,
    _mask_phone,
    _normalize_phone_digits,
    _phone_key,
    _phone_matches,
)
from app.services.order_messages import money
from app.services.notice_pace import is_paced
from app.services.pickup_deadline_service import check_open_pickups, pickup_deadline_from_today, pickup_limit
from app.services.pricing_service import OrderPricing, price_order
from app.services.public_address_service import public_base_url
from app.services.staff_notifications import (
    RESERVATION_LINE,
    build_stock_reservation_message,
    dispatch_staff_notification,
    send_message,
    staff_reservation_link,
)
from app.services.task_claims import claim_task, wait_turn
from app.timezone_utils import BRASILIA_TZ, now_brasilia, to_brasilia

PICKUP, DELIVERY = "pickup", "delivery"


def get_configured_reservation_ttl_minutes(db: Session) -> int:
    """Retorna o prazo em minutos configurado no /admin para reservas avulsas (padrao 30 min)."""
    snap = store_config_service.get_store_settings_snapshot(db)
    try:
        ttl = int(snap.get("reservation_ttl_minutes") or 30)
    except (TypeError, ValueError):
        ttl = 30
    return max(1, min(1440, ttl))


def pickup_expires_at(db: Session, start: datetime | None = None) -> datetime:
    """Fim do ultimo dia para retirar, com a mesma regra dos pedidos pagos na retirada."""
    last_day = pickup_deadline_from_today(db, to_brasilia(start) if start else None)
    return datetime.combine(last_day, time(23, 59, 59), tzinfo=BRASILIA_TZ).astimezone(timezone.utc)


def reservation_price(reservation: Reservation, product: Product | None) -> Decimal:
    """O preco combinado na reserva; as antigas, sem ele, seguem o preco atual."""
    price = reservation.unit_price if reservation.unit_price is not None else product.price if product else 0
    return Decimal(price).quantize(Decimal("0.01"))


def expire_overdue_reservations(
    db: Session,
    *,
    product_id: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Encerra as reservas vencidas e devolve o produto ao estoque.

    Roda no processo de fundo e tambem antes de cada consulta. A reserva muda de estado em um passo
    so, entao dois processos juntos nao devolvem o mesmo produto duas vezes.
    """
    now_utc = utc_now()
    stmt = select(
        Reservation.id,
        Reservation.reservation_code,
        Reservation.product_id,
        Reservation.quantity,
        Reservation.expires_at,
    ).where(
        Reservation.status == "active",
        Reservation.expires_at.is_not(None),
    )
    if product_id is not None:
        stmt = stmt.where(Reservation.product_id == product_id)

    candidates = db.execute(stmt).all()
    expired_codes: list[str] = []
    released_units = 0

    for res_id, res_code, prod_id, qty, exp_dt in candidates:
        if exp_dt is None or _ensure_utc(exp_dt) > now_utc:
            continue
        claimed = db.execute(
            update(Reservation)
            .where(Reservation.id == res_id, Reservation.status == "active")
            .values(status="expired")
        )
        if claimed.rowcount != 1:
            continue
        qty_int = int(qty)
        dec_res = db.execute(
            update(Inventory)
            .where(
                Inventory.product_id == prod_id,
                Inventory.quantity_reserved >= qty_int,
            )
            .values(quantity_reserved=Inventory.quantity_reserved - qty_int)
        )
        if dec_res.rowcount != 1:
            db.execute(
                update(Inventory)
                .where(Inventory.product_id == prod_id)
                .values(quantity_reserved=0)
            )
        expired_codes.append(str(res_code))
        released_units += qty_int

    if expired_codes:
        record_audit_log(
            db,
            action="reservations.expired_auto",
            entity_type="reservation",
            entity_id=expired_codes[0],
            actor_channel="system_reaper",
            after_data={
                "expired_codes": expired_codes,
                "released_units": released_units,
            },
        )
        if commit:
            db.commit()
        else:
            db.flush()

    return {
        "expired_count": len(expired_codes),
        "expired_codes": expired_codes,
        "released_units": released_units,
    }


def notify_expiring_reservations(
    db: Session,
    *,
    warning_window_seconds: int = 120,
    settings: Any = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Um lembrete no WhatsApp para quem ainda nao pagou pelo site. A retirada tem o seu em `pickups.py`."""
    from app.services.whatsapp_cloud_service import build_whatsapp_sender

    now_utc = utc_now()
    rows = (
        db.scalars(
            select(Reservation)
            .options(joinedload(Reservation.product))
            .where(
                Reservation.status == "active",
                Reservation.expires_at.is_not(None),
                Reservation.customer_phone.is_not(None),
                or_(Reservation.fulfillment.is_(None), Reservation.fulfillment == DELIVERY),
            )
        )
        .unique()
        .all()
    )

    sent_codes: list[str] = []
    skipped_codes: list[str] = []
    base_url = public_base_url(db, settings or get_settings())
    client, cfg = build_whatsapp_sender(db, settings, transport=transport)
    if client is None or cfg is None:
        return {"reminded_count": 0, "reminded_codes": [], "skipped_reason": "wuzapi_inactive"}

    for res in rows:
        exp_dt = _ensure_utc(res.expires_at) if res.expires_at else None
        if exp_dt is None:
            continue
        remaining_sec = (exp_dt - now_utc).total_seconds()
        if remaining_sec <= 0 or remaining_sec > warning_window_seconds:
            continue
        phone = (res.customer_phone or "").strip()
        if not phone:
            continue

        # Marcado antes de enviar: dois processos nao mandam o mesmo lembrete
        if not claim_task(db, f"reservation_expiring:{res.reservation_code}"):
            skipped_codes.append(res.reservation_code)
            continue

        mins_left = max(1, int((remaining_sec + 59) // 60))
        prod_name = res.product.name if res.product else f"Produto #{res.product_id}"
        text = (
            "LEMBRETE DE RESERVA\n"
            f"Código: {res.reservation_code}\n"
            f"Produto: {res.quantity}x {prod_name}\n"
            f"Tempo restante: cerca de {mins_left} min\n"
            "Se o prazo encerrar sem pagamento, o produto volta ao estoque.\n\n"
        ) + (
            f"{RESERVATION_LINE}{base_url}/reservas/{res.reservation_code}"
            if base_url
            else "Para pagar, abra Reservas no site da loja e digite o código."
        )
        dispatch_ok = False
        err_msg: str | None = None
        provider_id: str | None = None
        queued = is_paced(settings or get_settings())
        try:
            resp = None if queued else send_message(client, phone, text)
            dispatch_ok = True
            if isinstance(resp, dict):
                provider_id = (
                    resp.get("data", {}).get("Id")
                    if isinstance(resp.get("data"), dict)
                    else resp.get("message_id")
                )
        except (AlphatrixBaseError, httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
            err_msg = redact_sensitive_text(str(exc))[:240]

        db.add(
            NotificationDispatchLog(
                event_type="reservation_expiring",
                department="cliente",
                reference_code=res.reservation_code,
                recipient_phone=phone,
                provider=getattr(client, "provider", "wuzapi"),
                recipient_name=res.customer_name or "Cliente",
                message=text,
                status="pending_retry" if queued else "sent" if dispatch_ok else "failed",
                external_id=str(provider_id) if provider_id else None,
                error_message=err_msg,
            )
        )
        db.commit()
        if dispatch_ok:
            sent_codes.append(res.reservation_code)

    return {
        "reminded_count": len(sent_codes),
        "reminded_codes": sent_codes,
        "skipped_already_sent": len(skipped_codes),
    }


# Cada reserva tira o item da venda sem ninguem ter pago
_MAX_ACTIVE_PER_PERSON = 3
_MAX_UNPAID_PER_DAY = 6


def check_reservation_limit(
    db: Session,
    *,
    phone: str | None,
    session_id: str | None,
    user_id: int | None,
    pickup: bool = False,
    ignore: int | None = None,
) -> None:
    """Uma pessoa nao pode prender o estoque reservando de novo a cada prazo que vence."""
    user = db.get(User, user_id) if user_id else None
    if user is not None and rbac_service.is_panel_role(user.role):
        return
    # Em ordem, para duas reservas da mesma pessoa nao ficarem uma esperando a outra
    for key in sorted(filter(None, (_phone_key(phone), session_id))):
        wait_turn(db, f"reservation:{key}")
    if pickup and user is not None:
        check_open_pickups(db, user, lock=True)
    # A reserva para retirada dura dias: a aberta conta mesmo quando nao e de hoje
    recent = db.execute(
        select(
            Reservation.status,
            Reservation.fulfillment,
            Reservation.customer_phone,
            Reservation.session_id,
            Reservation.user_id,
        ).where(
            or_(
                Reservation.status == "active",
                and_(Reservation.status == "expired", Reservation.created_at >= utc_now() - timedelta(days=1)),
            ),
            Reservation.id != (ignore or 0),
        )
    ).all()
    mine = [
        row
        for row in recent
        if _phone_matches(row.customer_phone, phone)
        or (session_id and row.session_id == session_id)
        or (user_id and row.user_id == user_id)
    ]
    active = [row for row in mine if row.status == "active"]
    to_pick_up = sum(row.fulfillment == PICKUP for row in active)
    if pickup and to_pick_up >= (limit := pickup_limit(db)):
        raise DomainValidationError(
            f"Você já tem {to_pick_up} {'reserva' if to_pick_up == 1 else 'reservas'} para retirar na loja, e o "
            f"limite é {limit}. Retire o que está separado ou escolha receber em casa."
        )
    if len(active) >= _MAX_ACTIVE_PER_PERSON:
        raise DomainValidationError(
            f"Você já tem {_MAX_ACTIVE_PER_PERSON} reservas abertas. Pague ou espere uma vencer para reservar mais."
        )
    if len(mine) >= _MAX_UNPAID_PER_DAY:
        raise DomainValidationError(
            f"Você já fez {_MAX_UNPAID_PER_DAY} reservas sem pagar nas últimas 24 horas. "
            "Compre pelo site ou fale com a loja."
        )


@dataclass(frozen=True)
class _ReservationRequest:
    """Pedido de reserva com os textos ja limpos."""

    product_id: int
    quantity: int
    fulfillment: str
    ttl_minutes: int | None
    expires_at: datetime
    customer_id: int | None
    user_id: int | None
    session_id: str | None
    name: str | None
    phone: str | None
    payment: str | None
    notes: str
    idempotency_key: str | None


def _hold_minutes(db: Session, hold_minutes: int | None, hold_hours: int | None) -> int:
    if hold_minutes is not None:
        return max(1, min(1440, int(hold_minutes)))
    if hold_hours is not None:
        return max(1, min(1440, int(hold_hours) * 60))
    return get_configured_reservation_ttl_minutes(db)


def _reservation_notes(
    name: str | None, phone: str | None, payment: str | None, deadline: str, notes: str | None
) -> str:
    parts = [f"{label}: {value}" for label, value in (("Cliente", name), ("Telefone", phone), ("Pagamento", payment)) if value]
    parts.append(f"Prazo: {deadline}")
    if notes and notes.strip():
        parts.append(notes.strip())
    return " | ".join(parts)


def _same_reservation(db: Session, request: _ReservationRequest) -> Reservation | None:
    """O mesmo pedido de novo: pela chave ou, sem ela, igual e feito no ultimo minuto."""
    if request.idempotency_key:
        return db.scalar(select(Reservation).where(Reservation.idempotency_key == request.idempotency_key))
    if not (request.session_id or (request.name and request.phone)):
        return None
    recent_cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)
    filters = [
        Reservation.product_id == request.product_id,
        Reservation.quantity == request.quantity,
        Reservation.status == "active",
        Reservation.fulfillment == request.fulfillment,
        Reservation.notes == request.notes,
    ]
    if request.session_id:
        filters.append(Reservation.session_id == request.session_id)
    found = db.scalar(select(Reservation).where(*filters).order_by(Reservation.id.desc()))
    return found if found is not None and _ensure_utc(found.created_at) >= recent_cutoff else None


def _repeated_reservation_answer(
    db: Session, reservation: Reservation, request: _ReservationRequest
) -> dict[str, Any]:
    product = db.scalar(
        select(Product)
        .options(joinedload(Product.inventory))
        .where(Product.id == reservation.product_id)
    )
    inv = product.inventory if product else None
    return {
        "reservation_id": reservation.id,
        "reservation_code": reservation.reservation_code,
        "product_id": reservation.product_id,
        "product_name": product.name if product else f"Produto #{reservation.product_id}",
        "product_sku": product.sku if product else "",
        "quantity": reservation.quantity,
        "customer_name": reservation.customer_name or request.name,
        "customer_phone": reservation.customer_phone or request.phone,
        "payment_method": reservation.payment_method or request.payment,
        "status": reservation.status,
        **_how_it_ends(db, reservation, request.ttl_minutes),
        "remaining_sellable_stock": inv.sellable_quantity if inv is not None else 0,
        "idempotent_replay": True,
        "staff_notification": {"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
    }


def _how_it_ends(db: Session, reservation: Reservation, ttl_minutes: int | None) -> dict[str, Any]:
    """Como o cliente recebe, ate quando vale e o link, que so existe para quem recebe em casa."""
    expires_at = reservation.expires_at
    until = to_brasilia(expires_at) if expires_at else None
    pickup = reservation.fulfillment == PICKUP
    return {
        "fulfillment": reservation.fulfillment,
        "ttl_minutes": None if pickup else ttl_minutes,
        "expires_at": _ensure_utc(expires_at).isoformat() if expires_at else None,
        "expires_at_brasilia": until.strftime("%d/%m/%Y às %H:%M") if until else None,
        "pickup_until": until.strftime("%d/%m/%Y") if pickup and until else None,
        "pickup_address": _store_address(db) if pickup else None,
        "payment_url": None if pickup else f"/reservas/{reservation.reservation_code}",
    }


def _store_address(db: Session) -> str | None:
    return (store_config_service.get_store_settings_snapshot(db).get("address") or "").strip() or None


def hold_stock(db: Session, product: Product, quantity: int) -> None:
    """Separa a quantidade, se ainda houver saldo.

    Conferir e descontar no mesmo comando evita vender a mesma peca duas vezes.
    """
    res_update = db.execute(
        update(Inventory)
        .where(
            Inventory.product_id == product.id,
            (Inventory.quantity_available - Inventory.quantity_reserved) >= quantity,
        )
        .values(quantity_reserved=Inventory.quantity_reserved + quantity)
    )
    if res_update.rowcount != 1:
        db.rollback()
        fresh_inv = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
        available = fresh_inv.sellable_quantity if fresh_inv is not None else 0
        raise DomainValidationError(
            f"Só temos {available} un. de {product.name} para reservar.",
            details={
                "product_id": product.id,
                "requested_quantity": quantity,
                "available_stock": available,
            },
        )


def _save_reservation(
    db: Session, product: Product, request: _ReservationRequest, *, commit: bool
) -> Reservation:
    reservation = Reservation(
        reservation_code=f"RES-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}",
        product_id=product.id,
        customer_id=request.customer_id,
        user_id=request.user_id,
        session_id=request.session_id,
        customer_name=request.name,
        customer_phone=request.phone,
        payment_method=request.payment,
        quantity=request.quantity,
        fulfillment=request.fulfillment,
        unit_price=product.price,
        status="active",
        expires_at=request.expires_at,
        notes=request.notes,
        idempotency_key=request.idempotency_key,
    )
    try:
        db.add(reservation)
        if commit:
            db.commit()
            db.refresh(reservation)
        else:
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise DomainValidationError(
            f"O estoque de {product.name} mudou agora há pouco. Tente de novo.",
            details={"product_id": product.id, "requested_quantity": request.quantity},
        ) from exc
    return reservation


def tell_sales_team(
    db: Session,
    product: Product,
    reservation: Reservation,
    *,
    changed: bool = False,
    commit: bool = True,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Avisa vendas da reserva nova, ou de que o cliente trocou a forma de receber."""
    settings = settings or get_settings()
    pickup, ends = reservation.fulfillment == PICKUP, to_brasilia(reservation.expires_at)
    message = build_stock_reservation_message(
        customer_name=reservation.customer_name,
        customer_phone=reservation.customer_phone,
        payment_method=reservation.payment_method,
        product_name=product.name,
        product_sku=product.sku,
        quantity=reservation.quantity,
        reservation_code=reservation.reservation_code,
        is_pickup=pickup,
        changed=changed,
        deadline=f"{ends:%d/%m/%Y}" if pickup else f"{ends:%d/%m às %H:%M}",
        total=money(reservation_price(reservation, product) * reservation.quantity),
        panel_link=staff_reservation_link(db, settings, reservation.reservation_code) if pickup else "",
    )
    return dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=message,
        reference_code=reservation.reservation_code,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )


def create_reservation_logic(
    db: Session,
    *,
    product_id: int,
    quantity: int = 1,
    customer_id: int | None = None,
    user_id: int | None = None,
    session_id: str | None = None,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    payment_method: str | None = None,
    notes: str | None = None,
    hold_minutes: int | None = None,
    hold_hours: int | None = None,
    idempotency_key: str | None = None,
    fulfillment: str = DELIVERY,
    commit: bool = True,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Separa o produto e devolve a confirmacao.

    A quantidade sai do estoque na hora e volta sozinha se o prazo vencer. Quem chama precisa
    saber de quem e a retirada: aqui dentro nao da para conferir.
    """
    if fulfillment not in {PICKUP, DELIVERY}:
        raise DomainValidationError("Escolha entre retirar na loja e receber em casa.")
    pickup = fulfillment == PICKUP
    if quantity <= 0 or quantity > 20:
        raise DomainValidationError("A reserva vai de 1 a 20 unidades.")

    # Devolve ao estoque reservas expiradas antes de checar disponibilidade
    expire_overdue_reservations(db, product_id=product_id, commit=False)

    ttl_minutes = None if pickup else _hold_minutes(db, hold_minutes, hold_hours)
    expires_at = pickup_expires_at(db) if ttl_minutes is None else utc_now() + timedelta(minutes=ttl_minutes)
    deadline = f"{ttl_minutes} min" if ttl_minutes else f"até {to_brasilia(expires_at):%d/%m/%Y}"
    name, phone, payment = ((text or "").strip() or None for text in (customer_name, customer_phone, payment_method))
    request = _ReservationRequest(
        product_id=product_id,
        quantity=quantity,
        fulfillment=fulfillment,
        ttl_minutes=ttl_minutes,
        expires_at=expires_at,
        customer_id=customer_id,
        user_id=user_id,
        session_id=session_id,
        name=name,
        phone=phone,
        payment=payment,
        notes=_reservation_notes(name, phone, payment, deadline, notes),
        idempotency_key=(idempotency_key or "").strip()[:128] or None,
    )
    if (existing := _same_reservation(db, request)) is not None:
        return _repeated_reservation_answer(db, existing, request)

    product = db.scalar(
        select(Product)
        .options(joinedload(Product.inventory))
        .where(Product.id == product_id, Product.is_active.is_(True))
    )
    if product is None:
        raise ResourceNotFoundError(
            "Produto não encontrado.", details={"product_id": product_id}
        )
    check_reservation_limit(db, phone=phone, session_id=session_id, user_id=user_id, pickup=pickup)
    hold_stock(db, product, quantity)
    reservation = _save_reservation(db, product, request, commit=commit)

    refreshed_inv = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
    remaining_sellable = refreshed_inv.sellable_quantity if refreshed_inv is not None else 0
    staff_notif = tell_sales_team(
        db, product, reservation, commit=commit, wuzapi_transport=wuzapi_transport, settings=settings
    )
    return {
        "reservation_id": reservation.id,
        "reservation_code": reservation.reservation_code,
        "product_id": product.id,
        "product_name": product.name,
        "product_sku": product.sku,
        "product_price": f"{Decimal(product.price):.2f}",
        "total_amount": f"{Decimal(product.price) * reservation.quantity:.2f}",
        "quantity": reservation.quantity,
        "customer_name": name,
        "customer_phone": phone,
        "payment_method": payment,
        "status": reservation.status,
        **_how_it_ends(db, reservation, ttl_minutes),
        "remaining_sellable_stock": remaining_sellable,
        "staff_notification": staff_notif,
    }


def _serialize_reservation_lookup(
    db: Session,
    resv: Reservation,
    *,
    mask_pii: bool = False,
) -> dict[str, Any]:
    product = resv.product or db.get(Product, resv.product_id)
    inv = db.scalar(select(Inventory).where(Inventory.product_id == resv.product_id))
    order = db.get(Order, resv.order_id) if resv.order_id else None
    tx = (
        db.scalar(
            select(mercadopago_service.PaymentTransaction).where(
                mercadopago_service.PaymentTransaction.order_id == order.id
            )
        )
        if order is not None
        else None
    )
    raw_name = resv.customer_name or _extract_order_note_field(resv.notes, "Cliente")
    raw_phone = resv.customer_phone or _extract_order_note_field(resv.notes, "Telefone")
    raw_pay = resv.payment_method or _extract_order_note_field(resv.notes, "Pagamento")
    unit_price = reservation_price(resv, product)
    total_amount = (unit_price * int(resv.quantity)).quantize(Decimal("0.01"))

    now_utc = utc_now()
    exp_dt = _ensure_utc(resv.expires_at) if resv.expires_at else None
    rem_seconds = (
        max(0, int((exp_dt - now_utc).total_seconds()))
        if resv.status == "active" and exp_dt is not None
        else 0
    )
    rem_minutes = (rem_seconds + 59) // 60 if rem_seconds > 0 else 0
    pickup = resv.fulfillment == PICKUP
    return {
        "found": True,
        "reservation_id": resv.id,
        "reservation_code": resv.reservation_code,
        "product_id": resv.product_id,
        "product_name": product.name if product else f"Produto #{resv.product_id}",
        "product_sku": product.sku if product else "",
        "product_slug": product.slug if product else "",
        "product_image_url": product.image_url if product else "",
        "unit_price": f"{unit_price:.2f}",
        "total_amount": f"{total_amount:.2f}",
        "quantity": int(resv.quantity),
        "customer_name": _mask_name(raw_name) if mask_pii else raw_name,
        "customer_phone": _mask_phone(raw_phone) if mask_pii else raw_phone,
        "payment_method": raw_pay,
        "status": resv.status,
        **_how_it_ends(db, resv, get_configured_reservation_ttl_minutes(db)),
        "remaining_seconds": rem_seconds,
        "remaining_minutes": rem_minutes,
        "stock_returned": resv.status == "expired",
        "requires_login_to_pay": resv.status in {"active", "converted"} and not pickup,
        "can_pay_online": resv.status == "active" and rem_seconds > 0 and not pickup,
        "checkout_url": tx.checkout_url if tx is not None else None,
        "order_number": order.order_number if order else None,
        "order_status": order.status if order else None,
        "order_payment_status": order.payment_status if order else None,
        "remaining_sellable_stock": inv.sellable_quantity if inv is not None else 0,
    }


def _can_view_unmasked_reservation_pii(
    db: Session,
    resv: Reservation,
    requesting_user: User | None,
) -> bool:
    """Autoriza exibicao de nome/telefone sem mascara apenas para equipe do painel ou dono da reserva."""
    if requesting_user is None:
        return False
    if rbac_service.is_panel_role(requesting_user.role):
        return True
    if resv.user_id is not None and resv.user_id == requesting_user.id:
        return True
    # So o telefone confirmado por codigo prova de quem e a reserva; o do cadastro qualquer um digita
    return bool(requesting_user.phone_verified_at) and _has_phone(resv, requesting_user.phone)


def _has_phone(resv: Reservation, phone: str | None) -> bool:
    return _phone_matches(resv.customer_phone, phone) or _phone_matches(
        _extract_order_note_field(resv.notes, "Telefone"), phone
    )


def lookup_reservation_logic(
    db: Session,
    *,
    reservation_code: str | None = None,
    customer_phone: str | None = None,
    raise_if_missing: bool = False,
    mask_pii: bool = False,
    requesting_user: User | None = None,
    sender_phone: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Consulta uma reserva, ja encerrando as que venceram.

    So com o telefone, mostra apenas a reserva de quem prova ser o dono: a conversa que reservou, o
    WhatsApp de onde a mensagem veio (`sender_phone`) ou a conta. Os outros precisam do codigo.
    """
    expire_overdue_reservations(db, commit=True)

    clean_code = (reservation_code or "").strip().upper()
    clean_digits = _normalize_phone_digits(customer_phone)
    resv: Reservation | None = None

    if clean_code:
        resv = (
            db.scalars(
                select(Reservation)
                .options(joinedload(Reservation.product))
                .where(Reservation.reservation_code == clean_code)
            )
            .unique()
            .first()
        )
    elif len(clean_digits) >= 8:
        recent = (
            db.scalars(
                select(Reservation)
                .options(joinedload(Reservation.product))
                .order_by(Reservation.id.desc())
                .limit(100)
            )
            .unique()
            .all()
        )
        matched_rows = [
            r
            for r in recent
            if _has_phone(r, clean_digits)
            and (
                _phone_matches(sender_phone, clean_digits)
                or (session_id and r.session_id == session_id)
                or _can_view_unmasked_reservation_pii(db, r, requesting_user)
            )
        ]
        active_first = [r for r in matched_rows if r.status == "active"]
        resv = active_first[0] if active_first else (matched_rows[0] if matched_rows else None)

    if resv is None:
        if raise_if_missing:
            raise ResourceNotFoundError(
                f"Reserva '{clean_code or customer_phone}' não encontrada.",
                details={"reservation_code": clean_code or None},
            )
        return {
            "found": False,
            "reservation_code": clean_code or None,
            "message": "Não encontramos essa reserva. Confira o código, que começa com RES-.",
        }

    effective_mask = (
        not _can_view_unmasked_reservation_pii(db, resv, requesting_user) if mask_pii else False
    )
    return _serialize_reservation_lookup(db, resv, mask_pii=effective_mask)


def _payable_reservation(db: Session, code: str, user: User) -> Reservation:
    """A reserva, se esta pessoa pode paga-la. Vencida, paga ou cancelada vira um aviso claro."""
    resv = (
        db.scalars(
            select(Reservation)
            .options(joinedload(Reservation.product))
            .where(Reservation.reservation_code == code)
        )
        .unique()
        .first()
    )
    if resv is None:
        raise ResourceNotFoundError(f"Reserva '{code}' não encontrada.")
    if (
        resv.user_id is not None
        and resv.user_id != user.id
        and not rbac_service.is_admin_role(user.role)
    ):
        raise AuthorizationError("Você não tem permissão para pagar esta reserva.")
    if resv.fulfillment == PICKUP and resv.status == "active":
        raise DomainValidationError(
            "Esta reserva é para retirar e pagar na loja. Para receber em casa, peça a troca no atendimento."
        )
    if resv.status == "expired":
        raise DomainValidationError(
            "Esta reserva expirou porque o pagamento não foi finalizado no prazo configurado. O produto voltou ao estoque.",
            details={"reservation_code": resv.reservation_code, "status": "expired"},
        )
    if resv.status == "completed":
        existing_order = db.get(Order, resv.order_id) if resv.order_id else None
        raise DomainValidationError(
            f"Esta reserva já teve o pagamento aprovado e concluído (Pedido {existing_order.order_number if existing_order else ''}).",
            details={"reservation_code": resv.reservation_code, "status": "completed"},
        )
    if resv.status == "cancelled":
        raise DomainValidationError("Esta reserva foi cancelada e não pode mais ser paga.")
    return resv


def _payment_already_open(db: Session, resv: Reservation) -> dict[str, Any]:
    """A reserva ja virou pedido: devolve o mesmo link enquanto ele ainda espera o pagamento."""
    order = db.get(Order, resv.order_id)
    tx = db.scalar(
        select(mercadopago_service.PaymentTransaction).where(
            mercadopago_service.PaymentTransaction.order_id == resv.order_id
        )
    )
    if order is None or order.status != "pending" or tx is None:
        raise DomainValidationError("Esta reserva já foi convertida para pagamento anteriormente.")
    return {
        "reservation_code": resv.reservation_code,
        "order_number": order.order_number,
        "order_status": order.status,
        "payment_status": order.payment_status,
        "checkout_url": tx.checkout_url,
        "environment": tx.environment,
        "already_initiated": True,
    }


def _online_method(db: Session, settings: Any, payment_method: str) -> str:
    """Confere se da para cobrar pela internet e devolve a forma de pagamento valida."""
    mp_ready = mercadopago_connection.is_mercadopago_checkout_ready(db)
    if not mp_ready["ready"]:
        raise ConfigurationError(
            "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
        )
    if settings.app_env == "production" and (
        payment_method == "mercadopago_sandbox" or mp_ready["sandbox_enabled"]
    ):
        raise DomainValidationError(
            "Pagamentos em Modo Sandbox não são permitidos em produção."
        )
    if payment_method in {"mercadopago_sandbox", "mercadopago_pix", "mercadopago_checkout"}:
        return payment_method
    return "mercadopago_sandbox" if mp_ready["sandbox_enabled"] else "mercadopago_checkout"


def claim_reservation(
    db: Session, resv: Reservation, product: Product, *, status: str, user_id: int | None
) -> None:
    """Prende a reserva para esta venda e passa o item de reservado para vendido."""
    claimed = db.execute(
        update(Reservation)
        .where(Reservation.id == resv.id, Reservation.status == "active")
        .values(status=status, user_id=user_id)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Esta reserva não está mais ativa.")
    qty = int(resv.quantity)
    stock_shift = db.execute(
        update(Inventory)
        .where(
            Inventory.product_id == product.id,
            Inventory.quantity_reserved >= qty,
            Inventory.quantity_available >= qty,
        )
        .values(
            quantity_reserved=Inventory.quantity_reserved - qty,
            quantity_available=Inventory.quantity_available - qty,
        )
    )
    if stock_shift.rowcount != 1:
        db.rollback()
        raise DomainValidationError(
            "Falha ao transferir estoque da reserva para o pedido de pagamento."
        )


def _reservation_customer(db: Session, user: User, name: str, phone: str | None, address: str) -> Customer:
    cust = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if cust is None:
        cust = Customer(
            user_id=user.id,
            name=name,
            email=user.email,
            phone=phone,
            address=address,
        )
        db.add(cust)
        db.flush()
        return cust
    if phone and not cust.phone:
        cust.phone = phone
    if not cust.address or is_pickup_address(cust.address):
        cust.address = address
    return cust


def _delivery_address(raw: str | None) -> str:
    address = " ".join((raw or "").split())
    if len(address) < 8 or is_pickup_address(address):
        raise DomainValidationError("Informe o endereço completo de entrega.")
    return address


def quote_reservation(db: Session, reservation_code: str, *, cep: str | None, user: User) -> OrderPricing:
    """Frete e total de quem vai receber a reserva em casa."""
    resv = _payable_reservation(db, reservation_code.strip().upper(), user)
    subtotal = reservation_price(resv, resv.product) * int(resv.quantity)
    return price_order(db, subtotal=subtotal, is_store_pickup=False, cep=cep, coupon_code=None)


def write_reservation_order(
    db: Session,
    resv: Reservation,
    product: Product,
    *,
    customer: Customer,
    name: str,
    phone: str | None,
    pricing: OrderPricing,
    **order_fields: Any,
) -> Order:
    """Grava o pedido que nasce da reserva, com o item, e liga os dois. Quem chama faz o commit."""
    qty = int(resv.quantity)
    order = Order(
        order_number=f"AX-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}",
        customer_id=customer.id,
        subtotal=pricing.subtotal,
        shipping_fee=pricing.shipping_fee,
        total_amount=pricing.total,
        recipient_name=name,
        recipient_phone=phone,
        **order_fields,
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            product_id=product.id,
            product_name=product.name,
            product_sku=product.sku,
            quantity=qty,
            unit_price=reservation_price(resv, product),
            line_total=pricing.subtotal,
        )
    )
    db.execute(
        update(Reservation)
        .where(Reservation.id == resv.id)
        .values(
            order_id=order.id,
            customer_id=customer.id,
            customer_name=name,
            customer_phone=phone,
        )
    )
    return order


def _undo_reservation_order(db: Session, resv: Reservation, product: Product, order: Order, qty: int) -> None:
    """O Mercado Pago falhou: devolve exatamente o que a reserva prendia e ela volta a valer."""
    db.execute(
        update(Inventory)
        .where(Inventory.product_id == product.id)
        .values(
            quantity_available=Inventory.quantity_available + qty,
            quantity_reserved=Inventory.quantity_reserved + qty,
        )
    )
    order.status = "cancelled"
    order.payment_status = "failed"
    db.execute(
        update(Reservation)
        .where(Reservation.id == resv.id)
        .values(status="active", order_id=None)
    )
    db.commit()


def convert_reservation_to_online_order(
    db: Session,
    *,
    reservation_code: str,
    user: User,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    shipping_address: str | None = None,
    shipping_cep: str | None = None,
    payment_method: str = "mercadopago_sandbox",
    mp_transport: Any = None,
    back_base_url: str = "http://127.0.0.1:8000",
    notification_url: str | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """A reserva vira pedido de entrega, com endereco e frete, esperando o pagamento pelo Mercado Pago."""
    expire_overdue_reservations(db, commit=True)
    resv = _payable_reservation(db, reservation_code.strip().upper(), user)
    if resv.status == "converted" and resv.order_id:
        return _payment_already_open(db, resv)

    cfg = settings or get_settings()
    method = _online_method(db, cfg, payment_method)
    product = resv.product or db.get(Product, resv.product_id)
    if product is None or not product.is_active:
        raise DomainValidationError("O produto desta reserva não está mais ativo.")

    # Endereco e frete antes de tudo: CEP que a loja nao atende nao pode mexer na reserva
    address = _delivery_address(shipping_address)
    quantity = int(resv.quantity)
    subtotal = reservation_price(resv, product) * quantity
    pricing = price_order(
        db, subtotal=subtotal, is_store_pickup=False, cep=shipping_cep or address, coupon_code=None
    )
    name = (customer_name or "").strip() or resv.customer_name or user.full_name
    phone = (customer_phone or "").strip() or resv.customer_phone
    claim_reservation(db, resv, product, status="converted", user_id=user.id)
    order = write_reservation_order(
        db,
        resv,
        product,
        customer=_reservation_customer(db, user, name, phone, address),
        name=name,
        phone=phone,
        pricing=pricing,
        user_id=user.id,
        status="pending",
        shipping_address=address,
        payment_method=method,
        payment_status="pending",
        notes=f"Entrega | Reserva {resv.reservation_code} | Cliente: {name} | Telefone: {phone or '-'}",
    )
    db.commit()
    try:
        tx = mercadopago_service.create_mercadopago_preference_for_order(
            db,
            cfg,
            order=order,
            payer_email=user.email,
            back_base_url=back_base_url,
            notification_url=notification_url,
            transport=mp_transport,
        )
    except Exception:
        _undo_reservation_order(db, resv, product, order, quantity)
        raise
    return {
        "reservation_code": resv.reservation_code,
        "order_number": order.order_number,
        "order_status": order.status,
        "payment_status": order.payment_status,
        "checkout_url": tx.checkout_url,
        "environment": tx.environment,
        "total_amount": f"{Decimal(order.total_amount):.2f}",
        "already_initiated": False,
    }
