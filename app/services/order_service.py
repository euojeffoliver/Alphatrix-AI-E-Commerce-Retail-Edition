"""Checkout simulado e gestao de pedidos com baixa transacional de estoque."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database.models import Cart, Customer, Inventory, Order, OrderItem, User
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.schemas.order import CheckoutRequest, OrderItemResponse, OrderListResponse, OrderResponse
from app.services.cart_service import calculate_shipping_fee, get_or_create_active_cart


def _generate_order_number() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = secrets.token_hex(3).upper()
    return f"AKI-{stamp}-{suffix}"


def _ensure_customer_profile(db: Session, user: User, shipping_address: str) -> Customer:
    """Return or create the Customer profile linked to an authenticated User."""
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is None:
        customer = Customer(
            user_id=user.id,
            name=user.full_name,
            email=user.email,
            address=shipping_address,
        )
        db.add(customer)
        db.flush()
    elif not customer.address:
        customer.address = shipping_address
    return customer


def serialize_order(order: Order) -> OrderResponse:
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
    )


def perform_simulated_checkout(
    db: Session,
    *,
    user: User,
    cart_token: str | None,
    payload: CheckoutRequest,
    idempotency_key: str | None = None,
) -> OrderResponse:
    """Convert an active cart into a confirmed simulated order and deduct operational inventory atomically."""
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
            return serialize_order(existing_order)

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

        shipping_fee = calculate_shipping_fee(subtotal)
        total_amount = (subtotal + shipping_fee).quantize(Decimal("0.01"))
        customer = _ensure_customer_profile(db, user, payload.shipping_address)

        order = Order(
            order_number=_generate_order_number(),
            idempotency_key=cleaned_idem,
            user_id=user.id,
            customer_id=customer.id,
            cart_id=cart.id,
            status="confirmed",
            subtotal=subtotal,
            shipping_fee=shipping_fee,
            total_amount=total_amount,
            shipping_address=payload.shipping_address,
            payment_method=payload.payment_method,
            payment_status="simulated_paid",
            notes=payload.notes,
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
    return serialize_order(loaded_order)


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
    if order.user_id != user.id and user.role != "admin":
        raise AuthorizationError("You do not have permission to view this order")

    return serialize_order(order)
