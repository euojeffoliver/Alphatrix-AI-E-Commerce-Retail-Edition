"""Regras de negocio operacionais validadas no backend, independentes do LLM.

Toda escrita disparada por Tool Calling passa por aqui (estoque, janela de 1h
entre entregas, limite de 2 alternativas no down-sell e escalonamento humano).
"""

from __future__ import annotations

import secrets
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.database.models import (
    Campaign,
    Candidate,
    Conversation,
    Customer,
    Delivery,
    ExchangeRequest,
    HumanHandoff,
    Inventory,
    Order,
    Product,
    Reservation,
)
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.services.catalog_service import serialize_product
from app.services.google_calendar_service import (
    cancel_google_delivery_event,
    create_or_update_delivery_event,
    get_active_google_connection,
    list_google_busy_slots,
)
from app.services.staff_notifications import (
    build_human_handoff_message,
    build_purchasing_delivery_message,
    build_stock_exchange_message,
    build_stock_reservation_message,
    dispatch_staff_notification,
)
from app.timezone_utils import normalize_wall_time_to_utc_slot, now_brasilia, to_brasilia

DELIVERY_OPEN_HOUR = 8
DELIVERY_CLOSE_HOUR = 19  # Janelas de 2h: 08:00, 10:00, 12:00, 14:00, 16:00, 18:00
DELIVERY_SLOT_DURATION_MINUTES = 120
MAX_DOWNSELL_ALTERNATIVES = 2


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def recommend_products_logic(
    db: Session,
    *,
    product_id: int | None = None,
    category_slug: str | None = None,
    strategy: str = "complementary",
    max_results: int = 3,
) -> dict[str, Any]:
    """Recommend in-stock products using contextual upsell, down-sell (max 2), or complementary rules."""
    normalized_strategy = strategy.strip().lower()
    if normalized_strategy not in {"upsell", "downsell", "complementary"}:
        raise DomainValidationError(
            "Invalid recommendation strategy; expected upsell, downsell, or complementary",
            details={"strategy": strategy},
        )

    effective_limit = (
        min(max_results, MAX_DOWNSELL_ALTERNATIVES)
        if normalized_strategy == "downsell"
        else min(max_results, 5)
    )

    reference_product: Product | None = None
    if product_id is not None:
        reference_product = db.scalar(
            select(Product)
            .options(joinedload(Product.category), joinedload(Product.inventory))
            .where(Product.id == product_id, Product.is_active.is_(True))
        )

    stmt = (
        select(Product)
        .options(joinedload(Product.category), joinedload(Product.inventory))
        .join(Inventory, Inventory.product_id == Product.id)
        .where(
            Product.is_active.is_(True),
            (Inventory.quantity_available - Inventory.quantity_reserved) > 0,
        )
    )

    if reference_product is not None:
        stmt = stmt.where(Product.id != reference_product.id)

    if category_slug:
        from app.database.models import Category

        stmt = stmt.join(Category, Product.category_id == Category.id).where(
            Category.slug == category_slug.strip().lower()
        )

    candidates = list(db.scalars(stmt).all())

    if reference_product is not None:
        ref_price = Decimal(reference_product.price)
        same_cat = [p for p in candidates if p.category_id == reference_product.category_id]
        other_cat = [p for p in candidates if p.category_id != reference_product.category_id]

        if normalized_strategy == "upsell":
            # Prefer higher-priced items in the same category, then overall higher-priced items
            higher_same = sorted(
                [p for p in same_cat if Decimal(p.price) > ref_price],
                key=lambda p: Decimal(p.price),
            )
            higher_other = sorted(
                [p for p in other_cat if Decimal(p.price) > ref_price],
                key=lambda p: Decimal(p.price),
            )
            ordered = higher_same + higher_other
            if not ordered:
                ordered = sorted(candidates, key=lambda p: Decimal(p.price), reverse=True)
        elif normalized_strategy == "downsell":
            # Prioriza ate 2 opcoes parecidas em estoque com preco estritamente menor que o item de referencia
            affinity_map: dict[str, tuple[str, ...]] = {
                "cozinha-cafe": ("termicos-bebidas", "eletro-cozinha", "organizacao-casa"),
                "eletro-cozinha": ("cozinha-cafe", "termicos-bebidas", "organizacao-casa"),
                "termicos-bebidas": ("cozinha-cafe", "eletro-cozinha", "organizacao-casa"),
                "organizacao-casa": ("cozinha-cafe", "eletronicos-iluminacao", "termicos-bebidas"),
                "eletronicos-iluminacao": ("organizacao-casa", "eletro-cozinha", "termicos-bebidas"),
            }
            ref_cat_slug = reference_product.category.slug if reference_product.category else ""
            affinity = affinity_map.get(ref_cat_slug, ())

            def _affinity_rank(prod: Product) -> int:
                slug = prod.category.slug if prod.category else ""
                return affinity.index(slug) if slug in affinity else len(affinity)

            cheaper_same = sorted(
                [p for p in same_cat if Decimal(p.price) < ref_price],
                key=lambda p: Decimal(p.price),
                reverse=True,
            )
            cheaper_related = sorted(
                [p for p in other_cat if Decimal(p.price) < ref_price],
                key=lambda p: (_affinity_rank(p), -Decimal(p.price)),
            )
            any_same = sorted(same_cat, key=lambda p: abs(Decimal(p.price) - ref_price))
            cheapest_any = sorted(candidates, key=lambda p: Decimal(p.price))

            seen_ids: set[int] = set()
            ordered = []
            # Sempre esgota opcoes estritamente mais baratas antes de sugerir itens de mesmo/maior valor
            for group in (cheaper_same, cheaper_related, any_same, cheapest_any):
                for item in group:
                    if item.id not in seen_ids:
                        seen_ids.add(item.id)
                        ordered.append(item)
        else:
            # Complementary: prefer featured/related items from complementary categories first
            ordered = sorted(
                other_cat, key=lambda p: (not p.is_featured, Decimal(p.price))
            ) + sorted(same_cat, key=lambda p: (not p.is_featured, Decimal(p.price)))
    else:
        ordered = sorted(candidates, key=lambda p: (not p.is_featured, Decimal(p.price)))

    selected = ordered[:effective_limit]
    has_cheaper_option = (
        any(Decimal(p.price) < Decimal(reference_product.price) for p in selected)
        if reference_product is not None
        else bool(selected)
    )
    return {
        "strategy": normalized_strategy,
        "reference_product_id": reference_product.id if reference_product else None,
        "reference_product": (
            {
                "id": reference_product.id,
                "sku": reference_product.sku,
                "name": reference_product.name,
                "price": f"{Decimal(reference_product.price):.2f}",
            }
            if reference_product is not None
            else None
        ),
        "has_cheaper_option": has_cheaper_option,
        "max_alternatives_enforced": effective_limit,
        "recommendations": [serialize_product(p).model_dump(mode="json") for p in selected],
    }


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
    hold_hours: int = 24,
    commit: bool = True,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Reserve operational inventory atomically and return reservation confirmation."""
    if quantity <= 0 or quantity > 20:
        raise DomainValidationError("Reservation quantity must be between 1 and 20 units")

    product = db.scalar(
        select(Product)
        .options(joinedload(Product.inventory))
        .where(Product.id == product_id, Product.is_active.is_(True))
    )
    if product is None:
        raise ResourceNotFoundError(
            f"Product {product_id} not found", details={"product_id": product_id}
        )

    # Reserva atomica condicional no banco impede super-reserva sob requisicoes simultaneas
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
            f"Cannot reserve {quantity} unit(s) of '{product.name}'; only {available} available.",
            details={
                "product_id": product.id,
                "requested_quantity": quantity,
                "available_stock": available,
            },
        )

    code = f"RES-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    expires_at = datetime.now(timezone.utc) + timedelta(hours=hold_hours)
    expires_at_brasilia = to_brasilia(expires_at).strftime("%d/%m/%Y às %H:%M")

    cleaned_name = (customer_name or "").strip() or None
    cleaned_phone = (customer_phone or "").strip() or None
    cleaned_payment = (payment_method or "").strip() or None
    note_parts: list[str] = []
    if cleaned_name:
        note_parts.append(f"Cliente: {cleaned_name}")
    if cleaned_phone:
        note_parts.append(f"Telefone: {cleaned_phone}")
    if cleaned_payment:
        note_parts.append(f"Pagamento: {cleaned_payment}")
    if notes and notes.strip():
        note_parts.append(notes.strip())
    elif not note_parts:
        note_parts.append("Reserva solicitada | Retirada e pagamento na loja")
    combined_notes = " | ".join(note_parts)

    reservation = Reservation(
        reservation_code=code,
        product_id=product.id,
        customer_id=customer_id,
        user_id=user_id,
        session_id=session_id,
        quantity=quantity,
        status="active",
        expires_at=expires_at,
        notes=combined_notes,
    )
    try:
        db.add(reservation)
        if commit:
            db.commit()
            db.refresh(reservation)
        else:
            db.flush()
    except IntegrityError:
        db.rollback()
        raise DomainValidationError(
            f"Cannot reserve {quantity} unit(s) of '{product.name}'; stock changed concurrently.",
            details={"product_id": product.id, "requested_quantity": quantity},
        )
    refreshed_inv = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
    remaining_sellable = refreshed_inv.sellable_quantity if refreshed_inv is not None else 0

    sales_msg = build_stock_reservation_message(
        customer_name=cleaned_name,
        customer_phone=cleaned_phone,
        payment_method=cleaned_payment,
        product_name=product.name,
        product_sku=product.sku,
        quantity=reservation.quantity,
        reservation_code=reservation.reservation_code,
    )
    staff_notif = dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=sales_msg,
        reference_code=reservation.reservation_code,
        db=db,
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )

    return {
        "reservation_id": reservation.id,
        "reservation_code": reservation.reservation_code,
        "product_id": product.id,
        "product_name": product.name,
        "product_sku": product.sku,
        "quantity": reservation.quantity,
        "customer_name": cleaned_name,
        "customer_phone": cleaned_phone,
        "payment_method": cleaned_payment,
        "status": reservation.status,
        "expires_at": reservation.expires_at.isoformat() if reservation.expires_at else None,
        "expires_at_brasilia": expires_at_brasilia,
        "remaining_sellable_stock": remaining_sellable,
        "staff_notification": staff_notif,
    }


def _find_conflicting_deliveries(
    db: Session,
    *,
    requested_start: datetime,
    requested_end: datetime,
    exclude_delivery_id: int | None = None,
) -> list[Delivery]:
    """Busca agendamentos ativos que conflitam com a janela exclusiva de 2 horas."""
    start_utc = normalize_wall_time_to_utc_slot(requested_start)
    end_utc = normalize_wall_time_to_utc_slot(requested_end)

    stmt = select(Delivery).where(
        and_(
            Delivery.status.in_(["scheduled", "rescheduled", "in_transit"]),
            Delivery.scheduled_start < end_utc,
            Delivery.scheduled_end > start_utc,
        )
    )
    if exclude_delivery_id is not None:
        stmt = stmt.where(Delivery.id != exclude_delivery_id)

    return list(db.scalars(stmt.order_by(Delivery.scheduled_start.asc())).all())


def _validate_delivery_window(scheduled_start: datetime) -> tuple[datetime, datetime]:
    """Valida horario de recebimento em Brasilia (08h as 18h) e calcula janela exclusiva de 2 horas."""
    start_utc = normalize_wall_time_to_utc_slot(scheduled_start)
    if start_utc.hour < DELIVERY_OPEN_HOUR or start_utc.hour >= DELIVERY_CLOSE_HOUR:
        raise DomainValidationError(
            f"Os agendamentos devem ocorrer entre {DELIVERY_OPEN_HOUR:02d}:00 e {DELIVERY_CLOSE_HOUR - 1:02d}:00 (horário de Brasília).",
            details={"requested_hour": start_utc.hour},
        )
    end_utc = start_utc + timedelta(minutes=DELIVERY_SLOT_DURATION_MINUTES)
    return start_utc, end_utc


def check_delivery_schedule_logic(
    db: Session, *, target_date: date, google_transport: Any = None
) -> dict[str, Any]:
    """Retorna todos os horarios livres e ocupados (DB local + Google Calendar, blocos de 2h)."""
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)

    existing = list(
        db.scalars(
            select(Delivery)
            .where(
                Delivery.status.in_(["scheduled", "rescheduled", "in_transit"]),
                Delivery.scheduled_start >= day_start,
                Delivery.scheduled_start < day_end,
            )
            .order_by(Delivery.scheduled_start.asc())
        ).all()
    )

    settings = get_settings()
    google_connected = get_active_google_connection(db) is not None
    google_busy = list_google_busy_slots(
        db, settings, target_date=target_date, transport=google_transport
    )

    available_slots: list[str] = []
    occupied_slots: list[dict[str, Any]] = []
    all_slots: list[dict[str, Any]] = []

    for ex in existing:
        s_utc = _ensure_utc(ex.scheduled_start)
        e_utc = _ensure_utc(ex.scheduled_end)
        occupied_slots.append(
            {
                "delivery_id": ex.id,
                "start": s_utc.isoformat(),
                "end": e_utc.isoformat(),
                "slot_time": s_utc.strftime("%H:%M"),
                "end_time": e_utc.strftime("%H:%M"),
                "status": ex.status,
                "notes": ex.notes,
                "source": "akitem_db",
            }
        )

    for g_start, g_end in google_busy:
        already_tracked = any(
            _ensure_utc(ex.scheduled_start) < g_end and _ensure_utc(ex.scheduled_end) > g_start
            for ex in existing
        )
        if not already_tracked:
            occupied_slots.append(
                {
                    "delivery_id": None,
                    "start": g_start.isoformat(),
                    "end": g_end.isoformat(),
                    "slot_time": g_start.strftime("%H:%M"),
                    "end_time": g_end.strftime("%H:%M"),
                    "status": "google_busy",
                    "notes": "Compromisso no Google Calendar conectado",
                    "source": "google_calendar",
                }
            )

    # Janelas fixas de 2 em 2 horas no mesmo dia: 08:00, 10:00, 12:00, 14:00, 16:00, 18:00
    for hour in range(DELIVERY_OPEN_HOUR, DELIVERY_CLOSE_HOUR, 2):
        slot_start = datetime.combine(target_date, time(hour, 0), tzinfo=timezone.utc)
        slot_end = slot_start + timedelta(minutes=DELIVERY_SLOT_DURATION_MINUTES)
        has_db_conflict = any(
            _ensure_utc(ex.scheduled_start) < slot_end
            and _ensure_utc(ex.scheduled_end) > slot_start
            for ex in existing
        )
        has_google_conflict = any(
            g_start < slot_end and g_end > slot_start for g_start, g_end in google_busy
        )
        has_conflict = has_db_conflict or has_google_conflict
        slot_iso = slot_start.strftime("%Y-%m-%dT%H:%M")
        if not has_conflict:
            available_slots.append(slot_iso)
        all_slots.append(
            {
                "time": slot_start.strftime("%H:%M"),
                "end_time": slot_end.strftime("%H:%M"),
                "iso": f"{slot_iso}:00Z",
                "available": not has_conflict,
                "source": "google_calendar" if has_google_conflict and not has_db_conflict else "akitem",
            }
        )

    return {
        "date": target_date.isoformat(),
        "slot_duration_minutes": DELIVERY_SLOT_DURATION_MINUTES,
        "google_calendar_connected": google_connected,
        "available_slots": available_slots,
        "occupied_slots": occupied_slots,
        "all_slots": all_slots,
    }


def schedule_delivery_logic(
    db: Session,
    *,
    scheduled_start: datetime,
    address: str | None = None,
    order_id: int | None = None,
    customer_id: int | None = None,
    company_name: str | None = None,
    driver_name: str | None = None,
    item_quantity: str | None = None,
    supplier_email: str | None = None,
    notes: str | None = None,
    commit: bool = True,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Agenda recebimento respeitando janela exclusiva de 2h, Google Calendar e aviso Wuzapi."""
    cleaned_company = (company_name or "").strip()
    cleaned_driver = (driver_name or "").strip()
    cleaned_qty = (item_quantity or "").strip()
    cleaned_email = (supplier_email or "").strip() or None
    cleaned_address = (address or "").strip() or (
        "Recebimento Loja AKITEM — Setor de Estoque" if cleaned_company else ""
    )
    if len(cleaned_address) < 8:
        raise DomainValidationError("Informe o endereço ou o nome da empresa responsável pela entrega")

    start_utc, end_utc = _validate_delivery_window(scheduled_start)

    if order_id is not None and db.get(Order, order_id) is None:
        raise ResourceNotFoundError(f"Order {order_id} not found", details={"order_id": order_id})

    settings = get_settings()
    conflicts = _find_conflicting_deliveries(
        db, requested_start=start_utc, requested_end=end_utc
    )
    google_busy = list_google_busy_slots(
        db, settings, target_date=start_utc.date(), transport=google_transport
    )
    google_conflicts = any(g_start < end_utc and g_end > start_utc for g_start, g_end in google_busy)
    if conflicts or google_conflicts:
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Delivery slot conflict: já existe um recebimento ou compromisso agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "requested_start": start_utc.isoformat(),
                "requested_end": end_utc.isoformat(),
                "conflicting_delivery_ids": [c.id for c in conflicts],
                "google_calendar_conflict": google_conflicts,
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    note_parts: list[str] = []
    if cleaned_company:
        note_parts.append(f"Empresa: {cleaned_company}")
    if cleaned_driver:
        note_parts.append(f"Entregador: {cleaned_driver}")
    if cleaned_qty:
        note_parts.append(f"Quantidade: {cleaned_qty}")
    if cleaned_company or cleaned_driver:
        note_parts.append("Nota Fiscal: obrigatória no ato do recebimento")
    if notes and notes.strip():
        note_parts.append(notes.strip())
    combined_notes = " | ".join(note_parts) if note_parts else None

    delivery = Delivery(
        order_id=order_id,
        customer_id=customer_id,
        scheduled_start=start_utc,
        scheduled_end=end_utc,
        status="scheduled",
        address=cleaned_address,
        supplier_email=cleaned_email,
        notes=combined_notes,
    )
    try:
        db.add(delivery)
        if commit:
            db.commit()
            db.refresh(delivery)
        else:
            db.flush()
    except IntegrityError:
        db.rollback()
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Delivery slot conflict: já existe um recebimento agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "requested_start": start_utc.isoformat(),
                "requested_end": end_utc.isoformat(),
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    cal_sync = create_or_update_delivery_event(
        db,
        settings,
        delivery,
        company_name=cleaned_company or None,
        driver_name=cleaned_driver or None,
        item_quantity=cleaned_qty or None,
        transport=google_transport,
        commit=commit,
    )

    date_lbl = _ensure_utc(delivery.scheduled_start).strftime("%d/%m/%Y")
    start_lbl = _ensure_utc(delivery.scheduled_start).strftime("%H:%M")
    end_lbl = _ensure_utc(delivery.scheduled_end).strftime("%H:%M")
    purchasing_alert = build_purchasing_delivery_message(
        delivery_id=delivery.id,
        date_label=date_lbl,
        start_time=start_lbl,
        end_time=end_lbl,
        company_name=cleaned_company or None,
        driver_name=cleaned_driver or None,
        item_quantity=cleaned_qty or None,
        google_calendar_link=cal_sync.get("google_event_link"),
    )
    staff_notif = dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=purchasing_alert,
        reference_code=f"DEL-{delivery.id}",
        db=db,
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )

    return {
        "delivery_id": delivery.id,
        "order_id": delivery.order_id,
        "scheduled_start": _ensure_utc(delivery.scheduled_start).isoformat(),
        "scheduled_end": _ensure_utc(delivery.scheduled_end).isoformat(),
        "date": date_lbl,
        "start_time": start_lbl,
        "end_time": end_lbl,
        "status": delivery.status,
        "address": delivery.address,
        "company_name": cleaned_company or None,
        "driver_name": cleaned_driver or None,
        "item_quantity": cleaned_qty or None,
        "supplier_email": delivery.supplier_email,
        "google_event_id": delivery.google_event_id,
        "google_event_link": delivery.google_event_link,
        "google_sync_status": delivery.google_sync_status,
        "notes": delivery.notes,
        "staff_notification": staff_notif,
    }


def reschedule_delivery_logic(
    db: Session,
    *,
    delivery_id: int,
    new_scheduled_start: datetime,
    notes: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Reagenda recebimento mantendo janela exclusiva de 2h, Google Calendar e Wuzapi."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise ResourceNotFoundError(
            f"Delivery {delivery_id} not found", details={"delivery_id": delivery_id}
        )
    if delivery.status in {"delivered", "cancelled"}:
        raise DomainValidationError(
            f"Cannot reschedule delivery {delivery_id} with status '{delivery.status}'"
        )

    settings = get_settings()
    start_utc, end_utc = _validate_delivery_window(new_scheduled_start)
    conflicts = _find_conflicting_deliveries(
        db,
        requested_start=start_utc,
        requested_end=end_utc,
        exclude_delivery_id=delivery.id,
    )
    old_start_utc = _ensure_utc(delivery.scheduled_start)
    old_end_utc = _ensure_utc(delivery.scheduled_end)
    google_busy = list_google_busy_slots(
        db, settings, target_date=start_utc.date(), transport=google_transport
    )
    google_conflicts = any(
        g_start < end_utc
        and g_end > start_utc
        and not (
            delivery.google_event_id
            and g_start == old_start_utc
            and g_end == old_end_utc
        )
        for g_start, g_end in google_busy
    )
    if conflicts or google_conflicts:
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Reschedule conflict: já existe outro recebimento agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "delivery_id": delivery.id,
                "requested_start": start_utc.isoformat(),
                "conflicting_delivery_ids": [c.id for c in conflicts],
                "google_calendar_conflict": google_conflicts,
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    previous_start = old_start_utc.isoformat()
    delivery.scheduled_start = start_utc
    delivery.scheduled_end = end_utc
    delivery.status = "rescheduled"
    if notes:
        delivery.notes = f"{delivery.notes} | Reagendamento: {notes}" if delivery.notes else notes

    try:
        db.commit()
        db.refresh(delivery)
    except IntegrityError:
        db.rollback()
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Reschedule conflict: já existe outro recebimento agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "delivery_id": delivery.id,
                "requested_start": start_utc.isoformat(),
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    cal_sync = create_or_update_delivery_event(
        db,
        settings,
        delivery,
        transport=google_transport,
    )
    date_lbl = _ensure_utc(delivery.scheduled_start).strftime("%d/%m/%Y")
    start_lbl = _ensure_utc(delivery.scheduled_start).strftime("%H:%M")
    end_lbl = _ensure_utc(delivery.scheduled_end).strftime("%H:%M")
    rebook_msg = build_purchasing_delivery_message(
        delivery_id=delivery.id,
        date_label=date_lbl,
        start_time=start_lbl,
        end_time=end_lbl,
        company_name=None,
        driver_name=None,
        item_quantity=None,
        google_calendar_link=cal_sync.get("google_event_link"),
    )
    dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=f"[REAGENDAMENTO]\n{rebook_msg}",
        reference_code=f"DEL-{delivery.id}",
        db=db,
        wuzapi_transport=wuzapi_transport,
    )

    return {
        "delivery_id": delivery.id,
        "previous_start": previous_start,
        "scheduled_start": _ensure_utc(delivery.scheduled_start).isoformat(),
        "scheduled_end": _ensure_utc(delivery.scheduled_end).isoformat(),
        "status": delivery.status,
        "address": delivery.address,
        "google_event_id": delivery.google_event_id,
        "google_event_link": delivery.google_event_link,
        "google_sync_status": delivery.google_sync_status,
        "notes": delivery.notes,
    }


def cancel_delivery_logic(
    db: Session,
    *,
    delivery_id: int,
    reason: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Cancela agendamento de recebimento no banco, no Google Calendar e avisa o gestor."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise ResourceNotFoundError(
            f"Delivery {delivery_id} not found", details={"delivery_id": delivery_id}
        )
    if delivery.status == "cancelled":
        return {
            "delivery_id": delivery.id,
            "status": "cancelled",
            "google_sync_status": delivery.google_sync_status,
        }

    settings = get_settings()
    cancel_google_delivery_event(db, settings, delivery, transport=google_transport, commit=False)
    delivery.status = "cancelled"
    if reason and reason.strip():
        delivery.notes = (
            f"{delivery.notes} | Cancelado: {reason.strip()}"
            if delivery.notes
            else f"Cancelado: {reason.strip()}"
        )
    db.commit()
    db.refresh(delivery)

    dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=(
            f"[AKITEM - RECEBIMENTO CANCELADO]\n"
            f"Agendamento: #{delivery.id}\n"
            f"Janela liberada: {_ensure_utc(delivery.scheduled_start).strftime('%d/%m/%Y %H:%M')}"
        ),
        reference_code=f"DEL-{delivery.id}",
        db=db,
        wuzapi_transport=wuzapi_transport,
    )
    return {
        "delivery_id": delivery.id,
        "status": delivery.status,
        "google_sync_status": delivery.google_sync_status,
    }


def register_exchange_request_logic(
    db: Session,
    *,
    reason: str,
    defect_description: str = "Solicitação de troca para perícia presencial na loja",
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
    notes: str | None = None,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Registra troca estruturada e despacha aviso WhatsApp ao responsavel de trocas."""
    cleaned_desc = (defect_description or "").strip() or "Solicitação de troca para perícia presencial na loja"
    if len(cleaned_desc) < 5:
        cleaned_desc = "Solicitação de troca para perícia presencial na loja"

    if product_id is not None and db.get(Product, product_id) is None:
        product_id = None
    if order_id is not None and db.get(Order, order_id) is None:
        order_id = None

    cleaned_order_num = (order_number or "").strip()
    if order_id is None and cleaned_order_num:
        matched_order = db.scalar(select(Order).where(Order.order_number == cleaned_order_num))
        if matched_order is not None:
            order_id = matched_order.id

    cleaned_name = (customer_name or "").strip() or "Cliente do WhatsApp"
    cleaned_phone = (customer_phone or "").strip() or None
    cleaned_payment = (payment_method or "").strip() or "Não informado"

    note_parts: list[str] = []
    if cleaned_order_num:
        note_parts.append(f"Pedido: {cleaned_order_num}")
    if customer_name and customer_name.strip():
        note_parts.append(f"Cliente: {cleaned_name}")
    if cleaned_phone:
        note_parts.append(f"Telefone: {cleaned_phone}")
    if payment_method and payment_method.strip():
        note_parts.append(f"Pagamento: {cleaned_payment}")
    note_parts.append("Perícia presencial: levar produto na embalagem sem marcas de uso + Nota Fiscal")
    if notes and notes.strip():
        note_parts.append(f"Obs: {notes.strip()}")

    protocol = f"EXC-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    exchange = ExchangeRequest(
        protocol=protocol,
        order_id=order_id,
        product_id=product_id,
        customer_id=customer_id,
        product_description=product_description,
        reason=(reason or "Solicitação de troca").strip()[:120],
        defect_description=cleaned_desc,
        status="open",
        requires_human_review=True,
        notes=" | ".join(note_parts),
    )
    db.add(exchange)
    db.commit()
    db.refresh(exchange)

    exchange_msg = build_stock_exchange_message(
        customer_name=cleaned_name,
        customer_phone=cleaned_phone,
        product_label=exchange.product_description or "produto informado no pedido",
        order_number=cleaned_order_num or "-",
        payment_method=cleaned_payment,
        defect_description=cleaned_desc,
        protocol=exchange.protocol,
        preferred_schedule=preferred_schedule,
        has_photo=has_photo,
    )
    staff_notif = dispatch_staff_notification(
        department="estoque",
        event_type="exchange",
        message=exchange_msg,
        reference_code=exchange.protocol,
        db=db,
        wuzapi_transport=wuzapi_transport,
    )

    return {
        "exchange_request_id": exchange.id,
        "protocol": exchange.protocol,
        "order_number": cleaned_order_num or None,
        "customer_name": (customer_name or "").strip() or None,
        "customer_phone": cleaned_phone,
        "payment_method": (payment_method or "").strip() or None,
        "product_id": exchange.product_id,
        "product_description": exchange.product_description,
        "reason": exchange.reason,
        "defect_description": exchange.defect_description,
        "status": exchange.status,
        "requires_human_review": exchange.requires_human_review,
        "notes": exchange.notes,
        "staff_notification": staff_notif,
    }


def estimate_behavioral_profile(text: str) -> tuple[str, str]:
    """Gera leitura comportamental preliminar DISC e Eneagrama a partir das respostas do candidato."""
    lower = text.lower()
    disc_scores = {
        "Dominância (D)": sum(
            kw in lower
            for kw in ("lider", "meta", "resultado", "decis", "desafio", "rápido", "rapido", "objetivo", "proativ")
        ),
        "Influência (I)": sum(
            kw in lower
            for kw in ("comunic", "equipe", "cliente", "vendas", "vendedor", "atendimento", "pessoas", "relacion", "entusiasmo", "caixa")
        ),
        "Estabilidade (S)": sum(
            kw in lower
            for kw in ("calma", "paciên", "pacien", "apoio", "rotina", "colabora", "empatia", "constância", "dedica")
        ),
        "Conformidade (C)": sum(
            kw in lower
            for kw in ("processo", "detalhe", "anális", "analis", "qualidade", "organiza", "planilha", "dados", "estoque", "confer", "reposi", "invent")
        ),
    }
    disc_profile = max(disc_scores.items(), key=lambda item: item[1])[0]
    if disc_scores[disc_profile] == 0:
        disc_profile = "Influência (I) / Estabilidade (S) — Preliminar"

    enneagram_map = {
        "Dominância (D)": "Tipo 8 (Desafiador) / Tipo 3 (Realizador) — Referência Preliminar",
        "Influência (I)": "Tipo 3 (Realizador) / Tipo 7 (Entusiasta) — Referência Preliminar",
        "Estabilidade (S)": "Tipo 2 (Prestativo) / Tipo 9 (Pacificador) — Referência Preliminar",
        "Conformidade (C)": "Tipo 1 (Perfeccionista) / Tipo 5 (Investigador) — Referência Preliminar",
    }
    enneagram_profile = enneagram_map.get(
        disc_profile, "Tipo 2 / Tipo 3 — Referência Preliminar"
    )
    return disc_profile, enneagram_profile


def register_candidate_logic(
    db: Session,
    *,
    full_name: str,
    email: str | None = None,
    position_applied: str = "Banco de Talentos AKITEM",
    age: int | None = None,
    stock_or_sales_experience: str | None = None,
    phone: str | None = None,
    experience_summary: str | None = None,
    interview_answers: dict[str, Any] | None = None,
    disc_profile: str | None = None,
    enneagram_profile: str | None = None,
    evaluation_summary: str | None = None,
) -> dict[str, Any]:
    """Armazena candidato pre-entrevistado no banco de talentos com leitura DISC e Eneagrama."""
    cleaned_email = (email or "").strip().lower() or "banco-talentos@akitem.local"
    if "@" not in cleaned_email:
        raise DomainValidationError("Candidate email is invalid", details={"email": email})

    answers = dict(interview_answers or {})
    if age is not None:
        answers["age"] = int(age)
    if stock_or_sales_experience:
        answers["stock_or_sales_experience"] = stock_or_sales_experience.strip()

    combined_text = (
        f"{experience_summary or ''} {stock_or_sales_experience or ''} "
        f"{answers} {position_applied}"
    )
    est_disc, est_enneagram = estimate_behavioral_profile(combined_text)
    final_disc = disc_profile or est_disc
    final_enneagram = enneagram_profile or est_enneagram

    summary = evaluation_summary or (
        f"Pré-entrevista concluída ({position_applied}). "
        f"Idade: {age if age is not None else 'não informada'}. "
        f"Experiência estoque/vendas: {stock_or_sales_experience or 'informada no resumo'}. "
        f"Referência preliminar: DISC={final_disc}; Eneagrama={final_enneagram}. "
        "Armazenado no banco de talentos e encaminhado ao responsável."
    )

    candidate = Candidate(
        full_name=full_name.strip(),
        email=cleaned_email,
        phone=phone,
        position_applied=(position_applied or "Banco de Talentos AKITEM").strip(),
        experience_summary=experience_summary or stock_or_sales_experience,
        interview_answers_json=answers,
        disc_profile=final_disc,
        enneagram_profile=final_enneagram,
        evaluation_summary=summary,
        status="talent_bank",
    )
    db.add(candidate)
    db.commit()
    db.refresh(candidate)

    return {
        "candidate_id": candidate.id,
        "full_name": candidate.full_name,
        "email": candidate.email,
        "age": age,
        "stock_or_sales_experience": stock_or_sales_experience,
        "position_applied": candidate.position_applied,
        "disc_profile": candidate.disc_profile,
        "enneagram_profile": candidate.enneagram_profile,
        "evaluation_summary": candidate.evaluation_summary,
        "status": candidate.status,
    }


def prepare_campaign_logic(
    db: Session,
    *,
    title: str,
    season_or_event: str,
    message_template: str,
    target_segment: str = "all_customers",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Registra campanha sazonal preparada no banco (sem disparo externo automatico)."""
    campaign = Campaign(
        title=title.strip()[:200],
        season_or_event=season_or_event.strip()[:120],
        target_segment=target_segment.strip()[:120],
        message_template=message_template.strip(),
        status="prepared",
        metadata_json={"external_dispatch_enabled": False, **(metadata or {})},
    )
    db.add(campaign)
    db.commit()
    db.refresh(campaign)

    return {
        "campaign_id": campaign.id,
        "title": campaign.title,
        "season_or_event": campaign.season_or_event,
        "target_segment": campaign.target_segment,
        "message_template": campaign.message_template,
        "status": campaign.status,
        "external_dispatch": False,
    }


def create_human_handoff_logic(
    db: Session,
    *,
    reason: str,
    context_summary: str,
    priority: str = "medium",
    conversation_id: int | None = None,
    customer_id: int | None = None,
    customer_phone: str | None = None,
    customer_name: str | None = None,
    last_message: str | None = None,
    channel: str | None = None,
    dispatch_whatsapp: bool = True,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Register a Human-in-the-Loop escalation and optionally notify Atendimento Humano via Wuzapi."""
    normalized_priority = priority.strip().lower()
    if normalized_priority not in {"low", "medium", "high", "urgent"}:
        normalized_priority = "medium"

    conv: Conversation | None = None
    if conversation_id is not None:
        conv = db.get(Conversation, conversation_id)
        if conv is not None:
            conv.status = "escalated"
        else:
            conversation_id = None

    resolved_phone = (customer_phone or "").strip() or None
    resolved_name = (customer_name or "").strip() or None
    if customer_id is not None:
        cust = db.get(Customer, customer_id)
        if cust is None:
            customer_id = None
        else:
            if not resolved_phone and cust.phone:
                resolved_phone = cust.phone
            if not resolved_name and cust.user is not None and cust.user.full_name:
                resolved_name = cust.user.full_name

    if not resolved_phone and conv is not None and conv.session_id.startswith("wuzapi_"):
        candidate_digits = conv.session_id.removeprefix("wuzapi_")
        if candidate_digits.isdigit():
            resolved_phone = candidate_digits

    enriched_context = context_summary.strip()
    if resolved_phone and resolved_phone not in enriched_context:
        enriched_context = f"{enriched_context} | WhatsApp: {resolved_phone}"

    handoff = HumanHandoff(
        conversation_id=conversation_id,
        customer_id=customer_id,
        reason=reason.strip()[:200],
        priority=normalized_priority,
        status="pending",
        context_summary=enriched_context,
    )
    db.add(handoff)
    db.commit()
    db.refresh(handoff)

    staff_notif: dict[str, Any] | None = None
    if dispatch_whatsapp:
        channel_label = (
            "WhatsApp"
            if (channel or "").startswith("whatsapp") or (conv and conv.channel.startswith("whatsapp"))
            else "Chat do Site"
        )
        msg_body = build_human_handoff_message(
            handoff_id=handoff.id,
            customer_phone=resolved_phone,
            customer_name=resolved_name,
            reason=handoff.reason,
            last_message=last_message,
            channel_label=channel_label,
        )
        staff_notif = dispatch_staff_notification(
            department="atendimento_humano",
            event_type="human_handoff",
            message=msg_body,
            reference_code=f"ATD-{handoff.id}",
            db=db,
            wuzapi_transport=wuzapi_transport,
        )

    return {
        "handoff_id": handoff.id,
        "conversation_id": handoff.conversation_id,
        "reason": handoff.reason,
        "priority": handoff.priority,
        "status": handoff.status,
        "context_summary": handoff.context_summary,
        "customer_phone": resolved_phone,
        "staff_notification": staff_notif,
    }
