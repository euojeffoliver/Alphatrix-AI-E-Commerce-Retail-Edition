"""Checkout (retirada na loja / entrega) e gestao de pedidos com baixa transacional de estoque."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.database.models import Cart, Customer, Inventory, Order, OrderItem, User
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ResourceNotFoundError,
)
from app.schemas.order import CheckoutRequest, OrderItemResponse, OrderListResponse, OrderResponse
from app.services.cart_service import calculate_shipping_fee, get_or_create_active_cart
from app.services import mercadopago_service
from app.services.rbac_service import is_admin_role
from app.services.staff_notifications import (
    build_checkout_pickup_message,
    build_courier_delivery_message,
    dispatch_staff_notification,
)
from app.services.store_config_service import get_store_settings_snapshot

_PAYMENT_LABELS: dict[str, str] = {
    "pickup_pix": "PIX na retirada",
    "pickup_card": "Cartão na retirada",
    "pickup_cash": "Dinheiro na retirada",
    "simulated_pix": "PIX",
    "simulated_credit_card": "Cartão de Crédito",
    "simulated_boleto": "Boleto Bancário",
    "mercadopago_sandbox": "Mercado Pago (Sandbox)",
    "mercadopago_pix": "Mercado Pago PIX",
}


def _generate_order_number() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = secrets.token_hex(3).upper()
    return f"AKI-{stamp}-{suffix}"


def _ensure_customer_profile(
    db: Session,
    user: User,
    shipping_address: str,
    *,
    customer_name: str | None = None,
    customer_phone: str | None = None,
) -> Customer:
    """Return or create the Customer profile linked to an authenticated User."""
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is None:
        customer = Customer(
            user_id=user.id,
            name=customer_name or user.full_name,
            email=user.email,
            phone=customer_phone,
            address=shipping_address,
        )
        db.add(customer)
        db.flush()
    else:
        if customer_name and not customer.name:
            customer.name = customer_name
        if customer_phone:
            customer.phone = customer_phone
        if not customer.address:
            customer.address = shipping_address
    return customer


def serialize_order(
    order: Order,
    *,
    staff_notification: dict[str, Any] | None = None,
    checkout_url: str | None = None,
    payment_provider: str | None = None,
    payment_environment: str | None = None,
) -> OrderResponse:
    """Serialize an ORM Order and its immutable OrderItems."""
    return OrderResponse(
        id=order.id,
        order_number=order.order_number,
        user_id=order.user_id,
        status=order.status,
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        subtotal=Decimal(order.subtotal).quantize(Decimal("0.01")),
        shipping_fee=Decimal(order.shipping_fee).quantize(Decimal("0.01")),
        total_amount=Decimal(order.total_amount).quantize(Decimal("0.01")),
        shipping_address=order.shipping_address,
        notes=order.notes,
        created_at=order.created_at,
        items=[
            OrderItemResponse(
                product_id=item.product_id,
                product_sku=item.product_sku,
                product_name=item.product_name,
                quantity=item.quantity,
                unit_price=Decimal(item.unit_price).quantize(Decimal("0.01")),
                line_total=Decimal(item.line_total).quantize(Decimal("0.01")),
            )
            for item in order.items
        ],
        staff_notification=staff_notification,
        checkout_url=checkout_url,
        payment_provider=payment_provider,
        payment_environment=payment_environment,
    )


def perform_simulated_checkout(
    db: Session,
    *,
    user: User,
    cart_token: str | None,
    payload: CheckoutRequest,
    idempotency_key: str | None = None,
    wuzapi_transport: Any = None,
    mp_transport: Any = None,
    back_base_url: str = "http://127.0.0.1:8000",
    notification_url: str | None = None,
    settings: Settings | None = None,
) -> OrderResponse:
    """Convert an active cart into a confirmed or pending-payment order atomically."""
    resolved_settings = settings or get_settings()
    if resolved_settings.app_env == "production" and (
        payload.payment_method.startswith("simulated_")
        or payload.payment_method == "mercadopago_sandbox"
    ):
        # Em producao, bloqueia pagamentos simulados/sandbox para evitar pedidos confirmados sem cobranca real
        raise DomainValidationError(
            "Métodos de pagamento simulados ou sandbox não são permitidos em produção.",
            details={"payment_method": payload.payment_method},
        )
    is_mercadopago = payload.payment_method in {"mercadopago_sandbox", "mercadopago_pix"}
    if is_mercadopago:
        mp_ready = mercadopago_service.is_mercadopago_checkout_ready(db)
        if not mp_ready["ready"]:
            raise ConfigurationError(
                "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
            )

    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    if cleaned_idem is not None:
        existing_order = (
            db.scalars(
                select(Order)
                .options(joinedload(Order.items))
                .where(Order.user_id == user.id, Order.idempotency_key == cleaned_idem)
            )
            .unique()
            .first()
        )
        if existing_order is not None:
            existing_tx = (
                db.scalar(
                    select(mercadopago_service.PaymentTransaction).where(
                        mercadopago_service.PaymentTransaction.order_id == existing_order.id
                    )
                )
                if existing_order.payment_method in {"mercadopago_sandbox", "mercadopago_pix"}
                else None
            )
            return serialize_order(
                existing_order,
                checkout_url=existing_tx.checkout_url if existing_tx else None,
                payment_provider="mercadopago" if existing_tx else None,
                payment_environment=existing_tx.environment if existing_tx else None,
            )

    from app.services.operations_service import expire_overdue_reservations

    expire_overdue_reservations(db, commit=True)
    cart = get_or_create_active_cart(db, cart_token=cart_token, user=user)
    if not cart.items:
        raise DomainValidationError("Cannot checkout an empty cart")

    # Ordena itens por product_id para evitar deadlocks em compras concorrentes com multiplos itens
    ordered_items = sorted(cart.items, key=lambda ci: ci.product_id)

    # Trava atomicamente o carrinho para impedir dois checkouts simultaneos sobre o mesmo carrinho
    cart_lock = db.execute(
        update(Cart)
        .where(Cart.id == cart.id, Cart.status == "active")
        .values(status="converting")
    )
    if cart_lock.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Checkout already in progress or cart already converted")

    try:
        subtotal = Decimal("0.00")
        order_line_specs: list[tuple[int, str, str, int, Decimal, Decimal]] = []

        for item in ordered_items:
            product = item.product
            if not product.is_active:
                db.rollback()
                raise DomainValidationError(
                    f"Product '{product.name}' is no longer available for purchase",
                    details={"product_id": product.id},
                )

            # Debito condicional atomico no banco impede overselling sob requisicoes simultaneas
            stock_update = db.execute(
                update(Inventory)
                .where(
                    Inventory.product_id == product.id,
                    (Inventory.quantity_available - Inventory.quantity_reserved) >= item.quantity,
                )
                .values(quantity_available=Inventory.quantity_available - item.quantity)
            )
            if stock_update.rowcount != 1:
                db.rollback()
                inv = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
                available = inv.sellable_quantity if inv is not None else 0
                raise DomainValidationError(
                    f"Insufficient stock for '{product.name}'. Requested {item.quantity}, available {available}.",
                    details={
                        "product_id": product.id,
                        "requested_quantity": item.quantity,
                        "available_stock": available,
                    },
                )

            unit_price = Decimal(product.price).quantize(Decimal("0.01"))
            line_total = (unit_price * item.quantity).quantize(Decimal("0.01"))
            subtotal += line_total
            order_line_specs.append(
                (product.id, product.name, product.sku, item.quantity, unit_price, line_total)
            )

        is_store_pickup = payload.fulfillment_mode == "store_pickup" or payload.payment_method.startswith(
            "pickup_"
        )
        if is_store_pickup:
            shipping_fee = Decimal("0.00")
            store_addr = (get_store_settings_snapshot(db).get("address") or "").strip()
            resolved_address = payload.shipping_address or (
                f"Retirada na loja — {store_addr}" if store_addr else "Retirada presencial na loja"
            )
            payment_status = "pending" if is_mercadopago else "pay_on_pickup"
            order_status = "pending" if is_mercadopago else "confirmed"
        else:
            shipping_fee = calculate_shipping_fee(subtotal)
            resolved_address = payload.shipping_address or "Entrega"
            payment_status = "pending" if is_mercadopago else "simulated_paid"
            order_status = "pending" if is_mercadopago else "confirmed"

        total_amount = (subtotal + shipping_fee).quantize(Decimal("0.01"))
        customer = _ensure_customer_profile(
            db,
            user,
            resolved_address,
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
        )

        notes_parts: list[str] = []
        fallback_customer_name = payload.customer_name or customer.name or user.full_name
        fallback_customer_phone = payload.customer_phone or customer.phone
        if is_store_pickup:
            notes_parts.append(f"Retirada na loja | Cliente: {fallback_customer_name}")
            if fallback_customer_phone:
                notes_parts.append(f"Telefone: {fallback_customer_phone}")
        if payload.notes:
            notes_parts.append(payload.notes)
        combined_notes = " | ".join(notes_parts) if notes_parts else None

        order = Order(
            order_number=_generate_order_number(),
            idempotency_key=cleaned_idem,
            user_id=user.id,
            customer_id=customer.id,
            cart_id=cart.id,
            status=order_status,
            subtotal=subtotal,
            shipping_fee=shipping_fee,
            total_amount=total_amount,
            shipping_address=resolved_address,
            payment_method=payload.payment_method,
            payment_status=payment_status,
            notes=combined_notes,
        )
        db.add(order)
        db.flush()

        for pid, pname, psku, qty, unit_price, line_total in order_line_specs:
            db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=pid,
                    product_name=pname,
                    product_sku=psku,
                    quantity=qty,
                    unit_price=unit_price,
                    line_total=line_total,
                )
            )

        db.execute(update(Cart).where(Cart.id == cart.id).values(status="converted"))
        db.commit()
    except IntegrityError:
        db.rollback()
        if cleaned_idem is not None:
            existing_order = (
                db.scalars(
                    select(Order)
                    .options(joinedload(Order.items))
                    .where(Order.user_id == user.id, Order.idempotency_key == cleaned_idem)
                )
                .unique()
                .first()
            )
            if existing_order is not None:
                return serialize_order(existing_order)
        raise DomainValidationError("Concurrent checkout conflict; please retry")
    except DomainValidationError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    loaded_order = (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.id == order.id)
            .execution_options(populate_existing=True)
        )
        .unique()
        .first()
    )
    assert loaded_order is not None

    if is_mercadopago:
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
            for item in loaded_order.items:
                db.execute(
                    update(Inventory)
                    .where(Inventory.product_id == item.product_id)
                    .values(quantity_available=Inventory.quantity_available + int(item.quantity))
                )
            loaded_order.status = "cancelled"
            loaded_order.payment_status = "failed"
            db.execute(update(Cart).where(Cart.id == cart.id).values(status="active"))
            db.commit()
            raise
        return serialize_order(
            loaded_order,
            checkout_url=tx.checkout_url,
            payment_provider="mercadopago",
            payment_environment=tx.environment,
        )

    pickup_msg = build_checkout_pickup_message(
        order_number=loaded_order.order_number,
        customer_name=fallback_customer_name,
        customer_phone=fallback_customer_phone,
        payment_label=_PAYMENT_LABELS.get(payload.payment_method, payload.payment_method),
        items_lines=[
            f"{it.quantity}x {it.product_name} ({it.product_sku}) - R$ {Decimal(it.line_total):.2f}"
            for it in loaded_order.items
        ],
        total_amount_str=f"{Decimal(loaded_order.total_amount):.2f}",
        fulfillment_label="Retirada na loja" if is_store_pickup else "Entrega",
        notes=payload.notes,
    )
    staff_notif = dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=pickup_msg,
        reference_code=loaded_order.order_number,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
        commit=True,
    )
    if not is_store_pickup:
        store_snap = get_store_settings_snapshot(db, settings=settings)
        courier_msg = build_courier_delivery_message(
            store_name=str(store_snap.get("store_name") or "ALPHATRIX"),
            order_number=loaded_order.order_number,
            items=[(it.product_name, int(it.quantity)) for it in loaded_order.items],
            pickup_address=str(store_snap.get("address") or "Consulte o endereço da loja"),
            delivery_address=loaded_order.shipping_address,
        )
        courier_notif = dispatch_staff_notification(
            department="entregadores",
            event_type="courier",
            message=courier_msg,
            reference_code=loaded_order.order_number,
            db=db,
            settings=settings,
            wuzapi_transport=wuzapi_transport,
            commit=True,
        )
        staff_notif["courier_notification"] = courier_notif
    return serialize_order(loaded_order, staff_notification=staff_notif)


def list_user_orders(db: Session, *, user: User) -> OrderListResponse:
    """List orders belonging to the authenticated user (most recent first)."""
    orders = (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.user_id == user.id)
            .order_by(Order.created_at.desc(), Order.id.desc())
        )
        .unique()
        .all()
    )
    return OrderListResponse(
        total=len(orders),
        items=[serialize_order(o) for o in orders],
    )


def get_order_by_number(db: Session, *, order_number: str, user: User) -> OrderResponse:
    """Retrieve a single order enforcing owner-or-admin authorization."""
    order = db.scalar(
        select(Order)
        .options(joinedload(Order.items))
        .where(Order.order_number == order_number.strip().upper())
    )
    if order is None:
        raise ResourceNotFoundError(
            f"Order '{order_number}' not found",
            details={"order_number": order_number},
        )
    if order.user_id != user.id and not is_admin_role(user.role):
        raise AuthorizationError("You do not have permission to view this order")

    return serialize_order(order)
