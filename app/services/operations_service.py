"""Regras de negocio operacionais validadas no backend, independentes do LLM.

Toda escrita disparada por Tool Calling passa por aqui (estoque, janela de 1h
entre entregas, limite de 2 alternativas no down-sell e escalonamento humano).
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterator

from sqlalchemy import and_, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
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
    OrderItem,
    Product,
    Reservation,
    User,
)
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ResourceNotFoundError,
)
from app.services import mercadopago_service, rbac_service, store_config_service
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

_DELIVERY_LOCKS_GUARD = threading.Lock()
_DELIVERY_DAY_LOCKS: dict[str, threading.RLock] = {}


@contextmanager
def acquire_delivery_day_lock(day_key: str) -> Iterator[None]:
    """Serializa verificacao e gravacao de janelas de entrega por data no processo."""
    with _DELIVERY_LOCKS_GUARD:
        lock = _DELIVERY_DAY_LOCKS.get(day_key)
        if lock is None:
            lock = threading.RLock()
            _DELIVERY_DAY_LOCKS[day_key] = lock
    with lock:
        yield


def _acquire_pg_delivery_advisory_lock(db: Session, day_key: str) -> None:
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        lock_id = int.from_bytes(hashlib.sha256(f"delivery:{day_key}".encode()).digest()[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:lid)"), {"lid": lock_id})


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_phone_digits(raw: str | None) -> str:
    return re.sub(r"\D", "", raw or "")


def _phone_matches(phone_a: str | None, phone_b: str | None) -> bool:
    da = _normalize_phone_digits(phone_a)
    db_digits = _normalize_phone_digits(phone_b)
    if len(da) < 8 or len(db_digits) < 8:
        return False
    return da[-8:] == db_digits[-8:]


def _fold_plain_text(raw: str | None) -> str:
    norm = unicodedata.normalize("NFKD", (raw or "").lower())
    without_accents = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9\s]", " ", without_accents)


def _meaningful_name_tokens(raw: str | None) -> set[str]:
    stop = {"da", "de", "do", "dos", "das", "e", "cliente", "sr", "sra"}
    return {
        tok
        for tok in _fold_plain_text(raw).split()
        if len(tok) >= 3 and tok not in stop
    }


def _mask_name(raw: str | None) -> str:
    parts = (raw or "").strip().split()
    if not parts:
        return "Cliente ALPHATRIX"
    if len(parts) == 1:
        p = parts[0]
        return f"{p[0]}{'*' * max(2, len(p) - 1)}"
    return f"{parts[0]} {parts[-1][0]}***"


def _mask_phone(raw: str | None) -> str:
    digits = _normalize_phone_digits(raw)
    if len(digits) < 4:
        return "****"
    return f"***-{digits[-4:]}"


def _extract_order_note_field(notes: str | None, label: str) -> str | None:
    if not notes:
        return None
    m = re.search(rf"{re.escape(label)}\s*:\s*([^|\n]+)", notes, re.IGNORECASE)
    return m.group(1).strip() if m else None


def get_configured_reservation_ttl_minutes(db: Session) -> int:
    """Retorna o prazo em minutos configurado no /admin para reservas avulsas (padrao 5 min)."""
    snap = store_config_service.get_store_settings_snapshot(db)
    try:
        ttl = int(snap.get("reservation_ttl_minutes") or 5)
    except (TypeError, ValueError):
        ttl = 5
    return max(1, min(1440, ttl))


def expire_overdue_reservations(
    db: Session,
    *,
    product_id: int | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Expira reservas avulsas cujo prazo venceu e devolve as unidades ao estoque vendavel."""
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

    return {"expired_count": len(expired_codes), "expired_codes": expired_codes, "released_units": released_units}


def notify_expiring_reservations(
    db: Session,
    *,
    warning_window_seconds: int = 120,
    settings: Any = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Envia 1 lembrete idempotente no WhatsApp para reservas avulsas prestes a expirar."""
    from app.database.models import NotificationDispatchLog
    from app.services.wuzapi_service import build_wuzapi_client_from_db

    now_utc = utc_now()
    rows = db.scalars(
        select(Reservation)
        .options(joinedload(Reservation.product))
        .where(
            Reservation.status == "active",
            Reservation.expires_at.is_not(None),
            Reservation.customer_phone.is_not(None),
        )
    ).unique().all()

    sent_codes: list[str] = []
    skipped_codes: list[str] = []
    client, cfg = build_wuzapi_client_from_db(db, settings, transport=transport)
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

        already_sent = db.scalar(
            select(NotificationDispatchLog.id).where(
                NotificationDispatchLog.event_type == "reservation_expiring",
                NotificationDispatchLog.reference_code == res.reservation_code,
            )
        )
        if already_sent is not None:
            skipped_codes.append(res.reservation_code)
            continue

        mins_left = max(1, int((remaining_sec + 59) // 60))
        prod_name = res.product.name if res.product else f"Produto #{res.product_id}"
        text = (
            "LEMBRETE DE RESERVA\n"
            f"Codigo: {res.reservation_code}\n"
            f"Produto: {res.quantity}x {prod_name}\n"
            f"Tempo restante: cerca de {mins_left} min\n"
            f"Concluir pagamento: /reservas/{res.reservation_code}\n"
            "Se o prazo encerrar sem pagamento, o item volta automaticamente ao estoque."
        )
        dispatch_ok = False
        err_msg: str | None = None
        provider_id: str | None = None
        try:
            resp = client.send_text_message(phone=phone, body=text)
            dispatch_ok = True
            if isinstance(resp, dict):
                provider_id = resp.get("data", {}).get("Id") if isinstance(resp.get("data"), dict) else resp.get("message_id")
        except Exception as exc:
            err_msg = str(exc)[:240]

        db.add(
            NotificationDispatchLog(
                event_type="reservation_expiring",
                department="cliente",
                reference_code=res.reservation_code,
                recipient_phone=phone,
                recipient_name=res.customer_name or "Cliente",
                message=text,
                status="sent" if dispatch_ok else "failed",
                external_id=str(provider_id) if provider_id else None,
                error_message=err_msg,
            )
        )
        db.commit()
        if dispatch_ok:
            sent_codes.append(res.reservation_code)

    return {"reminded_count": len(sent_codes), "reminded_codes": sent_codes, "skipped_already_sent": len(skipped_codes)}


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
    hold_minutes: int | None = None,
    hold_hours: int | None = None,
    idempotency_key: str | None = None,
    commit: bool = True,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Reserve operational inventory atomically and return reservation confirmation."""
    if quantity <= 0 or quantity > 20:
        raise DomainValidationError("Reservation quantity must be between 1 and 20 units")

    # Devolve ao estoque reservas expiradas antes de checar disponibilidade
    expire_overdue_reservations(db, product_id=product_id, commit=False)

    ttl_minutes = (
        max(1, min(1440, int(hold_minutes)))
        if hold_minutes is not None
        else (
            max(1, min(1440, int(hold_hours) * 60))
            if hold_hours is not None
            else get_configured_reservation_ttl_minutes(db)
        )
    )

    cleaned_name = (customer_name or "").strip() or None
    cleaned_phone = (customer_phone or "").strip() or None
    cleaned_payment = (payment_method or "").strip() or None
    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    note_parts: list[str] = []
    if cleaned_name:
        note_parts.append(f"Cliente: {cleaned_name}")
    if cleaned_phone:
        note_parts.append(f"Telefone: {cleaned_phone}")
    if cleaned_payment:
        note_parts.append(f"Pagamento: {cleaned_payment}")
    note_parts.append(f"Prazo: {ttl_minutes} min")
    if notes and notes.strip():
        note_parts.append(notes.strip())
    elif not cleaned_name and not cleaned_phone:
        note_parts.append("Reserva avulsa | Pagamento online ou retirada na loja")
    combined_notes = " | ".join(note_parts)

    existing_resv: Reservation | None = None
    if cleaned_idem and hasattr(Reservation, "idempotency_key"):
        existing_resv = db.scalar(
            select(Reservation).where(Reservation.idempotency_key == cleaned_idem)
        )
    elif session_id or (cleaned_name and cleaned_phone):
        recent_cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)
        filters = [
            Reservation.product_id == product_id,
            Reservation.quantity == quantity,
            Reservation.status == "active",
            Reservation.notes == combined_notes,
        ]
        if session_id:
            filters.append(Reservation.session_id == session_id)
        candidate_resv = db.scalar(
            select(Reservation).where(*filters).order_by(Reservation.id.desc())
        )
        if candidate_resv is not None and _ensure_utc(candidate_resv.created_at) >= recent_cutoff:
            existing_resv = candidate_resv

    if existing_resv is not None:
        product = db.scalar(
            select(Product)
            .options(joinedload(Product.inventory))
            .where(Product.id == existing_resv.product_id)
        )
        inv = product.inventory if product else None
        exp_dt = existing_resv.expires_at
        exp_br = to_brasilia(exp_dt).strftime("%d/%m/%Y às %H:%M") if exp_dt else None
        return {
            "reservation_id": existing_resv.id,
            "reservation_code": existing_resv.reservation_code,
            "product_id": existing_resv.product_id,
            "product_name": product.name if product else f"Produto #{existing_resv.product_id}",
            "product_sku": product.sku if product else "",
            "quantity": existing_resv.quantity,
            "customer_name": existing_resv.customer_name or cleaned_name,
            "customer_phone": existing_resv.customer_phone or cleaned_phone,
            "payment_method": existing_resv.payment_method or cleaned_payment,
            "status": existing_resv.status,
            "ttl_minutes": ttl_minutes,
            "expires_at": exp_dt.isoformat() if exp_dt else None,
            "expires_at_brasilia": exp_br,
            "payment_url": f"/reservas/{existing_resv.reservation_code}",
            "remaining_sellable_stock": inv.sellable_quantity if inv is not None else 0,
            "idempotent_replay": True,
            "staff_notification": {"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
        }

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
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)
    expires_at_brasilia = to_brasilia(expires_at).strftime("%d/%m/%Y às %H:%M")

    resv_kwargs: dict[str, Any] = {
        "reservation_code": code,
        "product_id": product.id,
        "customer_id": customer_id,
        "user_id": user_id,
        "session_id": session_id,
        "customer_name": cleaned_name,
        "customer_phone": cleaned_phone,
        "payment_method": cleaned_payment,
        "quantity": quantity,
        "status": "active",
        "expires_at": expires_at,
        "notes": combined_notes,
    }
    if cleaned_idem and hasattr(Reservation, "idempotency_key"):
        resv_kwargs["idempotency_key"] = cleaned_idem
    reservation = Reservation(**resv_kwargs)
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
    payment_url = f"/reservas/{reservation.reservation_code}"

    sales_msg = build_stock_reservation_message(
        customer_name=cleaned_name,
        customer_phone=cleaned_phone,
        payment_method=cleaned_payment,
        product_name=product.name,
        product_sku=product.sku,
        quantity=reservation.quantity,
        reservation_code=reservation.reservation_code,
        ttl_minutes=ttl_minutes,
        payment_link=payment_url,
    )
    staff_notif = dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=sales_msg,
        reference_code=reservation.reservation_code,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )

    return {
        "reservation_id": reservation.id,
        "reservation_code": reservation.reservation_code,
        "product_id": product.id,
        "product_name": product.name,
        "product_sku": product.sku,
        "product_price": f"{Decimal(product.price):.2f}",
        "quantity": reservation.quantity,
        "customer_name": cleaned_name,
        "customer_phone": cleaned_phone,
        "payment_method": cleaned_payment,
        "status": reservation.status,
        "ttl_minutes": ttl_minutes,
        "expires_at": reservation.expires_at.isoformat() if reservation.expires_at else None,
        "expires_at_brasilia": expires_at_brasilia,
        "payment_url": payment_url,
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
    raw_name = resv.customer_name or _extract_order_note_field(resv.notes, "Cliente")
    raw_phone = resv.customer_phone or _extract_order_note_field(resv.notes, "Telefone")
    raw_pay = resv.payment_method or _extract_order_note_field(resv.notes, "Pagamento")
    unit_price = Decimal(product.price).quantize(Decimal("0.01")) if product is not None else Decimal("0.00")
    total_amount = (unit_price * int(resv.quantity)).quantize(Decimal("0.01"))

    now_utc = utc_now()
    exp_dt = _ensure_utc(resv.expires_at) if resv.expires_at else None
    rem_seconds = (
        max(0, int((exp_dt - now_utc).total_seconds()))
        if resv.status == "active" and exp_dt is not None
        else 0
    )
    rem_minutes = (rem_seconds + 59) // 60 if rem_seconds > 0 else 0
    ttl_configured = get_configured_reservation_ttl_minutes(db)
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
        "ttl_minutes": ttl_configured,
        "remaining_seconds": rem_seconds,
        "remaining_minutes": rem_minutes,
        "expires_at": exp_dt.isoformat() if exp_dt else None,
        "expires_at_brasilia": to_brasilia(exp_dt).strftime("%d/%m/%Y às %H:%M") if exp_dt else None,
        "stock_returned": resv.status == "expired",
        "requires_login_to_pay": resv.status in {"active", "converted"},
        "can_pay_online": resv.status == "active" and rem_seconds > 0,
        "payment_url": f"/reservas/{resv.reservation_code}",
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
    from app.services.rbac_service import is_panel_role

    if is_panel_role(requesting_user.role):
        return True
    if resv.user_id is not None and resv.user_id == requesting_user.id:
        return True
    customer = db.scalar(select(Customer).where(Customer.user_id == requesting_user.id))
    if customer is not None and customer.phone:
        cust_digits = _normalize_phone_digits(customer.phone)
        if len(cust_digits) >= 8 and (
            _phone_matches(resv.customer_phone, cust_digits)
            or _phone_matches(_extract_order_note_field(resv.notes, "Telefone"), cust_digits)
        ):
            return True
    return False


def lookup_reservation_logic(
    db: Session,
    *,
    reservation_code: str | None = None,
    customer_phone: str | None = None,
    raise_if_missing: bool = False,
    mask_pii: bool = False,
    requesting_user: User | None = None,
) -> dict[str, Any]:
    """Consulta uma reserva avulsa atualizando antes expiracoes pendentes e retorno ao estoque."""
    expire_overdue_reservations(db, commit=True)

    clean_code = (reservation_code or "").strip().upper()
    clean_digits = _normalize_phone_digits(customer_phone)
    resv: Reservation | None = None

    if clean_code:
        resv = (
            db.scalars(
                select(Reservation)
                .options(joinedload(Reservation.product))
                .where(func.upper(Reservation.reservation_code) == clean_code)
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
            if _phone_matches(r.customer_phone, clean_digits)
            or _phone_matches(_extract_order_note_field(r.notes, "Telefone"), clean_digits)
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
            "message": "Não encontramos nenhuma reserva com esse código ou telefone.",
        }

    effective_mask = (
        not _can_view_unmasked_reservation_pii(db, resv, requesting_user)
        if mask_pii
        else False
    )
    return _serialize_reservation_lookup(db, resv, mask_pii=effective_mask)


def convert_reservation_to_online_order(
    db: Session,
    *,
    reservation_code: str,
    user: User,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    payment_method: str = "mercadopago_sandbox",
    mp_transport: Any = None,
    back_base_url: str = "http://127.0.0.1:8000",
    notification_url: str | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Converte uma reserva avulsa ativa em pedido online autenticado via Mercado Pago."""
    expire_overdue_reservations(db, commit=True)

    clean_code = reservation_code.strip().upper()
    resv = (
        db.scalars(
            select(Reservation)
            .options(joinedload(Reservation.product))
            .where(func.upper(Reservation.reservation_code) == clean_code)
        )
        .unique()
        .first()
    )
    if resv is None:
        raise ResourceNotFoundError(f"Reserva '{clean_code}' não encontrada.")

    if resv.user_id is not None and resv.user_id != user.id and not rbac_service.is_admin_role(user.role):
        raise AuthorizationError("Você não tem permissão para pagar esta reserva.")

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

    if resv.status == "converted" and resv.order_id:
        existing_order = db.get(Order, resv.order_id)
        existing_tx = db.scalar(
            select(mercadopago_service.PaymentTransaction).where(
                mercadopago_service.PaymentTransaction.order_id == resv.order_id
            )
        )
        if existing_order is not None and existing_order.status == "pending" and existing_tx is not None:
            return {
                "reservation_code": resv.reservation_code,
                "order_number": existing_order.order_number,
                "order_status": existing_order.status,
                "payment_status": existing_order.payment_status,
                "checkout_url": existing_tx.checkout_url,
                "environment": existing_tx.environment,
                "already_initiated": True,
            }
        raise DomainValidationError("Esta reserva já foi convertida para pagamento anteriormente.")

    mp_ready = mercadopago_service.is_mercadopago_checkout_ready(db)
    if not mp_ready["ready"]:
        raise ConfigurationError(
            "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
        )

    product = resv.product or db.get(Product, resv.product_id)
    if product is None or not product.is_active:
        raise DomainValidationError("O produto desta reserva não está mais ativo.")

    resolved_method = (
        payment_method
        if payment_method in {"mercadopago_sandbox", "mercadopago_pix"}
        else "mercadopago_sandbox"
    )
    qty = int(resv.quantity)

    # Claim atomico impede duas tentativas simultaneas de pagar a mesma reserva
    claimed = db.execute(
        update(Reservation)
        .where(Reservation.id == resv.id, Reservation.status == "active")
        .values(status="converted", user_id=user.id)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Reserva não está mais ativa para pagamento.")

    # Transfere a quantidade de reserved -> deducted available (sellable fica inalterado ate conclusao ou cancelamento)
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
        raise DomainValidationError("Falha ao transferir estoque da reserva para o pedido de pagamento.")

    resolved_name = (customer_name or "").strip() or resv.customer_name or user.full_name
    resolved_phone = (customer_phone or "").strip() or resv.customer_phone
    cust = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if cust is None:
        cust = Customer(
            user_id=user.id,
            name=resolved_name,
            email=user.email,
            phone=resolved_phone,
            address="Retirada / Pagamento Online via Reserva",
        )
        db.add(cust)
        db.flush()
    else:
        if resolved_phone and not cust.phone:
            cust.phone = resolved_phone

    unit_price = Decimal(product.price).quantize(Decimal("0.01"))
    subtotal = (unit_price * qty).quantize(Decimal("0.01"))
    order_number = f"AKI-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    order = Order(
        order_number=order_number,
        user_id=user.id,
        customer_id=cust.id,
        status="pending",
        subtotal=subtotal,
        shipping_fee=Decimal("0.00"),
        total_amount=subtotal,
        shipping_address="Retirada / Compra online via reserva avulsa",
        payment_method=resolved_method,
        payment_status="pending",
        notes=f"Origem: Reserva {resv.reservation_code} | Cliente: {resolved_name} | Telefone: {resolved_phone or '-'}",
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
            unit_price=unit_price,
            line_total=subtotal,
        )
    )
    db.execute(
        update(Reservation)
        .where(Reservation.id == resv.id)
        .values(order_id=order.id, customer_id=cust.id, customer_name=resolved_name, customer_phone=resolved_phone)
    )
    db.commit()

    loaded_order = (
        db.scalars(select(Order).options(joinedload(Order.items)).where(Order.id == order.id))
        .unique()
        .first()
    )
    assert loaded_order is not None

    cfg = settings or get_settings()
    try:
        tx = mercadopago_service.create_mercadopago_preference_for_order(
            db,
            cfg,
            order=loaded_order,
            payer_email=user.email,
            back_base_url=back_base_url,
            notification_url=notification_url,
            transport=mp_transport,
        )
    except Exception:
        # Restaura exatamente o hold da reserva caso a comunicacao com Mercado Pago falhe
        db.execute(
            update(Inventory)
            .where(Inventory.product_id == product.id)
            .values(
                quantity_available=Inventory.quantity_available + qty,
                quantity_reserved=Inventory.quantity_reserved + qty,
            )
        )
        loaded_order.status = "cancelled"
        loaded_order.payment_status = "failed"
        db.execute(
            update(Reservation)
            .where(Reservation.id == resv.id)
            .values(status="active", order_id=None)
        )
        db.commit()
        raise

    return {
        "reservation_code": resv.reservation_code,
        "order_number": loaded_order.order_number,
        "order_status": loaded_order.status,
        "payment_status": loaded_order.payment_status,
        "checkout_url": tx.checkout_url,
        "environment": tx.environment,
        "total_amount": f"{Decimal(loaded_order.total_amount):.2f}",
        "already_initiated": False,
    }


def _find_conflicting_deliveries(
    db: Session,
    *,
    requested_start: datetime,
    requested_end: datetime,
    exclude_delivery_id: int | None = None,
    for_update: bool = False,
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
    if for_update:
        stmt = stmt.with_for_update()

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
                "source": "alphatrix_db",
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
                "source": "google_calendar" if has_google_conflict and not has_db_conflict else "alphatrix",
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
    idempotency_key: str | None = None,
    commit: bool = True,
    defer_external_sync: bool = False,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Agenda recebimento respeitando janela exclusiva de 2h, idempotencia, Calendar e Wuzapi."""
    cleaned_company = (company_name or "").strip()
    cleaned_driver = (driver_name or "").strip()
    cleaned_qty = (item_quantity or "").strip()
    cleaned_email = (supplier_email or "").strip() or None
    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    cleaned_address = (address or "").strip() or (
        "Recebimento Loja ALPHATRIX — Setor de Estoque" if cleaned_company else ""
    )
    if len(cleaned_address) < 8:
        raise DomainValidationError("Informe o endereço ou o nome da empresa responsável pela entrega")

    start_utc, end_utc = _validate_delivery_window(scheduled_start)

    if cleaned_idem and hasattr(Delivery, "idempotency_key"):
        existing_deliv = db.scalar(
            select(Delivery).where(Delivery.idempotency_key == cleaned_idem)
        )
        if existing_deliv is not None:
            d_start = _ensure_utc(existing_deliv.scheduled_start)
            d_end = _ensure_utc(existing_deliv.scheduled_end)
            return {
                "delivery_id": existing_deliv.id,
                "order_id": existing_deliv.order_id,
                "scheduled_start": d_start.isoformat(),
                "scheduled_end": d_end.isoformat(),
                "date": d_start.strftime("%d/%m/%Y"),
                "start_time": d_start.strftime("%H:%M"),
                "end_time": d_end.strftime("%H:%M"),
                "status": existing_deliv.status,
                "address": existing_deliv.address,
                "company_name": cleaned_company or None,
                "driver_name": cleaned_driver or None,
                "item_quantity": cleaned_qty or None,
                "supplier_email": existing_deliv.supplier_email,
                "google_event_id": existing_deliv.google_event_id,
                "google_event_link": existing_deliv.google_event_link,
                "google_sync_status": existing_deliv.google_sync_status,
                "notes": existing_deliv.notes,
                "idempotent_replay": True,
                "staff_notification": {"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
            }

    if order_id is not None and db.get(Order, order_id) is None:
        raise ResourceNotFoundError(f"Order {order_id} not found", details={"order_id": order_id})

    resolved_settings = settings or get_settings()
    google_busy = list_google_busy_slots(
        db, resolved_settings, target_date=start_utc.date(), transport=google_transport
    )
    google_conflicts = any(g_start < end_utc and g_end > start_utc for g_start, g_end in google_busy)
    if google_conflicts:
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Delivery slot conflict: já existe um recebimento ou compromisso agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "requested_start": start_utc.isoformat(),
                "requested_end": end_utc.isoformat(),
                "conflicting_delivery_ids": [],
                "google_calendar_conflict": True,
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    day_key = start_utc.date().isoformat()
    with acquire_delivery_day_lock(day_key):
        if commit and not db.new and not db.dirty and not db.deleted:
            db.rollback()
        _acquire_pg_delivery_advisory_lock(db, day_key)
        conflicts = _find_conflicting_deliveries(
            db, requested_start=start_utc, requested_end=end_utc, for_update=True
        )
        if conflicts:
            suggested = check_delivery_schedule_logic(
                db, target_date=start_utc.date(), google_transport=google_transport
            )
            raise DomainValidationError(
                "Delivery slot conflict: já existe um recebimento ou compromisso agendado nesse intervalo exclusivo de 2 horas.",
                details={
                    "requested_start": start_utc.isoformat(),
                    "requested_end": end_utc.isoformat(),
                    "conflicting_delivery_ids": [c.id for c in conflicts],
                    "google_calendar_conflict": False,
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

        delivery_kwargs: dict[str, Any] = {
            "order_id": order_id,
            "customer_id": customer_id,
            "scheduled_start": start_utc,
            "scheduled_end": end_utc,
            "status": "scheduled",
            "address": cleaned_address,
            "supplier_email": cleaned_email,
            "notes": combined_notes,
        }
        if cleaned_idem and hasattr(Delivery, "idempotency_key"):
            delivery_kwargs["idempotency_key"] = cleaned_idem
        delivery = Delivery(**delivery_kwargs)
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

    if defer_external_sync:
        date_lbl = _ensure_utc(delivery.scheduled_start).strftime("%d/%m/%Y")
        start_lbl = _ensure_utc(delivery.scheduled_start).strftime("%H:%M")
        end_lbl = _ensure_utc(delivery.scheduled_end).strftime("%H:%M")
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
            "staff_notification": {"wuzapi_sent_count": 0, "deliveries": []},
        }

    return sync_delivery_external_notifications(
        db,
        delivery_id=delivery.id,
        company_name=cleaned_company or None,
        driver_name=cleaned_driver or None,
        item_quantity=cleaned_qty or None,
        google_transport=google_transport,
        wuzapi_transport=wuzapi_transport,
        settings=resolved_settings,
        commit=commit,
    )


def sync_delivery_external_notifications(
    db: Session,
    *,
    delivery_id: int,
    company_name: str | None = None,
    driver_name: str | None = None,
    item_quantity: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Sincroniza Calendar e dispara alerta Wuzapi pos-commit sem segurar lock SQL."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise ResourceNotFoundError(f"Delivery {delivery_id} not found", details={"delivery_id": delivery_id})

    resolved_settings = settings or get_settings()
    cleaned_company = (company_name or "").strip() or None
    cleaned_driver = (driver_name or "").strip() or None
    cleaned_qty = (item_quantity or "").strip() or None

    cal_sync = create_or_update_delivery_event(
        db,
        resolved_settings,
        delivery,
        company_name=cleaned_company,
        driver_name=cleaned_driver,
        item_quantity=cleaned_qty,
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
        company_name=cleaned_company,
        driver_name=cleaned_driver,
        item_quantity=cleaned_qty,
        google_calendar_link=cal_sync.get("google_event_link"),
    )
    staff_notif = dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=purchasing_alert,
        reference_code=f"DEL-{delivery.id}",
        db=db,
        settings=resolved_settings,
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
        "company_name": cleaned_company,
        "driver_name": cleaned_driver,
        "item_quantity": cleaned_qty,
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
    settings: Any = None,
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

    resolved_settings = settings or get_settings()
    start_utc, end_utc = _validate_delivery_window(new_scheduled_start)
    old_start_utc = _ensure_utc(delivery.scheduled_start)
    old_end_utc = _ensure_utc(delivery.scheduled_end)
    google_busy = list_google_busy_slots(
        db, resolved_settings, target_date=start_utc.date(), transport=google_transport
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
    if google_conflicts:
        suggested = check_delivery_schedule_logic(
            db, target_date=start_utc.date(), google_transport=google_transport
        )
        raise DomainValidationError(
            "Reschedule conflict: já existe outro recebimento agendado nesse intervalo exclusivo de 2 horas.",
            details={
                "delivery_id": delivery.id,
                "requested_start": start_utc.isoformat(),
                "conflicting_delivery_ids": [],
                "google_calendar_conflict": True,
                "available_slots_for_date": suggested["available_slots"],
            },
        )

    day_key = start_utc.date().isoformat()
    previous_start = old_start_utc.isoformat()
    with acquire_delivery_day_lock(day_key):
        _acquire_pg_delivery_advisory_lock(db, day_key)
        conflicts = _find_conflicting_deliveries(
            db,
            requested_start=start_utc,
            requested_end=end_utc,
            exclude_delivery_id=delivery.id,
            for_update=True,
        )
        if conflicts:
            suggested = check_delivery_schedule_logic(
                db, target_date=start_utc.date(), google_transport=google_transport
            )
            raise DomainValidationError(
                "Reschedule conflict: já existe outro recebimento agendado nesse intervalo exclusivo de 2 horas.",
                details={
                    "delivery_id": delivery.id,
                    "requested_start": start_utc.isoformat(),
                    "conflicting_delivery_ids": [c.id for c in conflicts],
                    "google_calendar_conflict": False,
                    "available_slots_for_date": suggested["available_slots"],
                },
            )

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
        resolved_settings,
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
        settings=resolved_settings,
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
            f"[ALPHATRIX - RECEBIMENTO CANCELADO]\n"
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
    cleaned_order_num = (order_number or "").strip().upper()
    if order_id is None and not cleaned_order_num:
        raise DomainValidationError(
            "Para solicitar uma troca, informe o número do pedido da compra.",
            details={"verification_error": "order_number_required"},
        )

    stmt = (
        select(Order)
        .options(joinedload(Order.items), joinedload(Order.customer), joinedload(Order.user))
    )
    if order_id is not None:
        stmt = stmt.where(Order.id == order_id)
    else:
        stmt = stmt.where(func.upper(Order.order_number) == cleaned_order_num)

    matched_order = db.scalars(stmt).unique().first()
    if matched_order is None:
        raise DomainValidationError(
            f"Não encontramos o pedido '{cleaned_order_num or order_id}' no sistema. "
            "Só é possível solicitar troca para uma compra real registrada na loja.",
            details={"verification_error": "order_not_found", "order_number": cleaned_order_num or None},
        )

    if matched_order.status == "cancelled" or matched_order.payment_status in {"pending", "failed", "refunded"}:
        raise DomainValidationError(
            f"O pedido '{matched_order.order_number}' está cancelado ou sem pagamento confirmado, "
            "portanto não está elegível para troca.",
            details={
                "verification_error": "order_not_eligible",
                "order_number": matched_order.order_number,
                "order_status": matched_order.status,
                "payment_status": matched_order.payment_status,
            },
        )

    if user_id is not None and matched_order.user_id is not None and matched_order.user_id != user_id:
        actor = db.get(User, user_id)
        if actor is None or not rbac_service.is_admin_role(actor.role):
            raise DomainValidationError(
                f"Os dados da conta logada não conferem com o titular do pedido '{matched_order.order_number}'.",
                details={"verification_error": "buyer_account_mismatch"},
            )

    note_phone = _extract_order_note_field(matched_order.notes, "Telefone")
    note_name = _extract_order_note_field(matched_order.notes, "Cliente")
    stored_phones = [
        p
        for p in (
            matched_order.customer.phone if matched_order.customer else None,
            note_phone,
        )
        if _normalize_phone_digits(p) and len(_normalize_phone_digits(p)) >= 8
    ]
    stored_names = [
        n
        for n in (
            matched_order.customer.name if matched_order.customer else None,
            matched_order.user.full_name if matched_order.user else None,
            note_name,
        )
        if (n or "").strip()
    ]

    cleaned_phone = (customer_phone or "").strip()
    cleaned_name = (customer_name or "").strip()
    if cleaned_phone and stored_phones:
        if not any(_phone_matches(cleaned_phone, sp) for sp in stored_phones):
            raise DomainValidationError(
                f"O telefone informado não confere com o comprador registrado no pedido '{matched_order.order_number}'.",
                details={"verification_error": "buyer_phone_mismatch"},
            )

    supplied_name_tokens = (
        _meaningful_name_tokens(cleaned_name)
        if cleaned_name and cleaned_name.lower() != "cliente do whatsapp"
        else set()
    )
    stored_name_tokens: set[str] = set()
    for sn in stored_names:
        stored_name_tokens.update(_meaningful_name_tokens(sn))

    if not stored_phones:
        if not supplied_name_tokens or not stored_name_tokens or not (supplied_name_tokens & stored_name_tokens):
            if cleaned_name and cleaned_name.lower() != "cliente do whatsapp":
                raise DomainValidationError(
                    f"Os dados do comprador não conferem com o titular do pedido '{matched_order.order_number}'.",
                    details={"verification_error": "buyer_identity_mismatch"},
                )
    elif supplied_name_tokens and stored_name_tokens and not (supplied_name_tokens & stored_name_tokens):
        raise DomainValidationError(
            f"O nome informado não confere com o comprador do pedido '{matched_order.order_number}'.",
            details={"verification_error": "buyer_name_mismatch"},
        )

    order_items = list(matched_order.items or [])
    if not order_items:
        raise DomainValidationError(
            f"O pedido '{matched_order.order_number}' não possui itens registrados para troca.",
            details={"verification_error": "order_has_no_items"},
        )

    matched_item: OrderItem | None = None
    if product_id is not None:
        matched_item = next((it for it in order_items if it.product_id == product_id), None)

    cleaned_prod_desc = (product_description or "").strip()
    if matched_item is None and cleaned_prod_desc:
        folded_desc = _fold_plain_text(cleaned_prod_desc)
        sku_hit = next(
            (it for it in order_items if it.product_sku and it.product_sku.lower() in cleaned_prod_desc.lower()),
            None,
        )
        if sku_hit is not None:
            matched_item = sku_hit
        else:
            desc_tokens = {t for t in folded_desc.split() if len(t) >= 3}
            best_item: OrderItem | None = None
            best_score = 0
            for it in order_items:
                item_tokens = {t for t in _fold_plain_text(it.product_name).split() if len(t) >= 3}
                score = len(desc_tokens & item_tokens)
                if score > best_score:
                    best_score = score
                    best_item = it
            if best_item is not None and best_score > 0:
                matched_item = best_item

    if matched_item is None:
        if product_id is not None or cleaned_prod_desc:
            items_label = ", ".join(f"{it.product_name} ({it.product_sku})" for it in order_items)
            raise DomainValidationError(
                f"O produto informado não faz parte do pedido '{matched_order.order_number}'. "
                f"Itens da compra: {items_label}.",
                details={"verification_error": "product_not_in_order"},
            )
        if len(order_items) == 1:
            matched_item = order_items[0]
        else:
            items_label = ", ".join(f"{it.product_name} ({it.product_sku})" for it in order_items)
            raise DomainValidationError(
                f"O pedido '{matched_order.order_number}' possui mais de um item ({items_label}). "
                "Informe qual item deseja trocar.",
                details={"verification_error": "product_selection_required"},
            )

    verified_name = stored_names[0] if stored_names else (cleaned_name or "Cliente ALPHATRIX")
    verified_phone = stored_phones[0] if stored_phones else (cleaned_phone or None)
    return {
        "verified": True,
        "order_id": matched_order.id,
        "order_number": matched_order.order_number,
        "order_status": matched_order.status,
        "payment_status": matched_order.payment_status,
        "payment_method": matched_order.payment_method,
        "customer_id": matched_order.customer_id,
        "buyer_name": verified_name,
        "buyer_phone": verified_phone,
        "product_id": matched_item.product_id,
        "product_name": matched_item.product_name,
        "product_sku": matched_item.product_sku,
        "product_description": f"{matched_item.product_name} ({matched_item.product_sku})",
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
    user_id: int | None = None,
    notes: str | None = None,
    idempotency_key: str | None = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Registra troca somente apos reconhecer dados reais da compra e avisa o setor no WhatsApp."""
    cleaned_desc = (defect_description or "").strip() or "Solicitação de troca para perícia presencial na loja"
    if len(cleaned_desc) < 5:
        cleaned_desc = "Solicitação de troca para perícia presencial na loja"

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
    order_id = verified["order_id"]
    cleaned_order_num = verified["order_number"]
    product_id = verified["product_id"]
    product_description = verified["product_description"]
    if customer_id is None:
        customer_id = verified["customer_id"]

    cleaned_name = (customer_name or "").strip() or verified["buyer_name"]
    cleaned_phone = (customer_phone or "").strip() or verified["buyer_phone"]
    cleaned_payment = (payment_method or "").strip() or verified["payment_method"] or "Não informado"
    cleaned_idem = (idempotency_key or "").strip()[:128] or None

    note_parts: list[str] = []
    if cleaned_order_num:
        note_parts.append(f"Pedido: {cleaned_order_num}")
    if cleaned_name:
        note_parts.append(f"Cliente: {cleaned_name}")
    if cleaned_phone:
        note_parts.append(f"Telefone: {cleaned_phone}")
    if payment_method and payment_method.strip():
        note_parts.append(f"Pagamento: {cleaned_payment}")
    note_parts.append("Perícia presencial: levar produto na embalagem sem marcas de uso + Nota Fiscal")
    if notes and notes.strip():
        note_parts.append(f"Obs: {notes.strip()}")
    combined_notes = " | ".join(note_parts)

    existing_exchange: ExchangeRequest | None = None
    if cleaned_idem and hasattr(ExchangeRequest, "idempotency_key"):
        existing_exchange = db.scalar(
            select(ExchangeRequest).where(ExchangeRequest.idempotency_key == cleaned_idem)
        )
    elif cleaned_phone or order_id is not None or customer_id is not None or cleaned_order_num:
        recent_cutoff = datetime.now(timezone.utc) - timedelta(seconds=60)
        candidate_exchange = db.scalar(
            select(ExchangeRequest)
            .where(
                ExchangeRequest.status == "open",
                ExchangeRequest.defect_description == cleaned_desc,
                ExchangeRequest.notes == combined_notes,
            )
            .order_by(ExchangeRequest.id.desc())
        )
        if candidate_exchange is not None and _ensure_utc(candidate_exchange.created_at) >= recent_cutoff:
            existing_exchange = candidate_exchange

    if existing_exchange is not None:
        return {
            "exchange_request_id": existing_exchange.id,
            "protocol": existing_exchange.protocol,
            "order_number": cleaned_order_num or None,
            "customer_name": (customer_name or "").strip() or None,
            "customer_phone": cleaned_phone,
            "payment_method": (payment_method or "").strip() or None,
            "product_id": existing_exchange.product_id,
            "product_description": existing_exchange.product_description,
            "reason": existing_exchange.reason,
            "defect_description": existing_exchange.defect_description,
            "status": existing_exchange.status,
            "requires_human_review": existing_exchange.requires_human_review,
            "notes": existing_exchange.notes,
            "idempotent_replay": True,
            "staff_notification": {"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
        }

    protocol = f"EXC-{now_brasilia().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    exchange_kwargs: dict[str, Any] = {
        "protocol": protocol,
        "order_id": order_id,
        "product_id": product_id,
        "customer_id": customer_id,
        "product_description": product_description,
        "reason": (reason or "Solicitação de troca").strip()[:120],
        "defect_description": cleaned_desc,
        "status": "open",
        "requires_human_review": True,
        "notes": combined_notes,
    }
    if cleaned_idem and hasattr(ExchangeRequest, "idempotency_key"):
        exchange_kwargs["idempotency_key"] = cleaned_idem
    exchange = ExchangeRequest(**exchange_kwargs)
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
        settings=settings,
        wuzapi_transport=wuzapi_transport,
    )

    return {
        "exchange_request_id": exchange.id,
        "protocol": exchange.protocol,
        "order_number": cleaned_order_num or None,
        "customer_name": cleaned_name,
        "customer_phone": cleaned_phone,
        "payment_method": cleaned_payment,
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
    position_applied: str = "Banco de Talentos ALPHATRIX",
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
    cleaned_email = (email or "").strip().lower() or "banco-talentos@alphatrix.local"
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
        position_applied=(position_applied or "Banco de Talentos ALPHATRIX").strip(),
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
    settings: Any = None,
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
            settings=settings,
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
