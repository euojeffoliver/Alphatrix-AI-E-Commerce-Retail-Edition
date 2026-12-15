"""Servico de carrinho para visitantes anonimos e clientes autenticados."""

from __future__ import annotations

import secrets
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database.models import Cart, CartItem, Product, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.schemas.cart import CartItemResponse, CartResponse

FREE_SHIPPING_THRESHOLD = Decimal("299.90")
STANDARD_SHIPPING_FEE = Decimal("19.90")


def _generate_cart_token() -> str:
    return secrets.token_urlsafe(24)


def _load_cart_with_items(db: Session, cart_id: int) -> Cart:
    # populate_existing evita colecao em cache desatualizada apos commit com expire_on_commit=False
    cart = (
        db.scalars(
            select(Cart)
            .options(
                joinedload(Cart.items)
                .joinedload(CartItem.product)
                .joinedload(Product.inventory)
            )
            .where(Cart.id == cart_id)
            .execution_options(populate_existing=True)
        )
        .unique()
        .first()
    )
    assert cart is not None
    return cart


def get_cart_item_count_readonly(
    db: Session,
    *,
    cart_token: str | None = None,
    user: User | None = None,
) -> int:
    """Retorna total de itens no carrinho ativo sem criar registros novos em requisicoes GET."""
    if not cart_token and user is None:
        return 0
    cart_id: int | None = None
    if user is not None:
        cart_id = db.scalar(
            select(Cart.id)
            .where(Cart.user_id == user.id, Cart.status == "active")
            .order_by(Cart.updated_at.desc())
            .limit(1)
        )
    if cart_id is None and cart_token:
        cart_id = db.scalar(
            select(Cart.id)
            .where(Cart.session_token == cart_token, Cart.status == "active")
            .limit(1)
        )
    if cart_id is None:
        return 0
    return int(
        db.scalar(
            select(func.coalesce(func.sum(CartItem.quantity), 0)).where(CartItem.cart_id == cart_id)
        )
        or 0
    )


def get_or_create_active_cart(
    db: Session,
    *,
    cart_token: str | None = None,
    user: User | None = None,
) -> Cart:
    """Resolve an active cart for a visitor token and/or authenticated user."""
    token_cart: Cart | None = None
    if cart_token:
        token_cart = db.scalar(
            select(Cart).where(Cart.session_token == cart_token, Cart.status == "active")
        )

    user_cart: Cart | None = None
    if user is not None:
        user_cart = db.scalar(
            select(Cart)
            .where(Cart.user_id == user.id, Cart.status == "active")
            .order_by(Cart.updated_at.desc())
        )

    # Se o cliente logou com itens no carrinho anonimo, fazemos o merge automaticamente
    if user is not None and token_cart is not None:
        if user_cart is None:
            token_cart.user_id = user.id
            db.commit()
            return _load_cart_with_items(db, token_cart.id)
        if token_cart.id != user_cart.id:
            merge_carts(db, source_cart=token_cart, target_cart=user_cart)
            return _load_cart_with_items(db, user_cart.id)
        return _load_cart_with_items(db, user_cart.id)

    if user_cart is not None:
        return _load_cart_with_items(db, user_cart.id)

    if token_cart is not None:
        return _load_cart_with_items(db, token_cart.id)

    new_cart = Cart(
        session_token=cart_token or _generate_cart_token(),
        user_id=user.id if user is not None else None,
        status="active",
    )
    try:
        db.add(new_cart)
        db.commit()
        return _load_cart_with_items(db, new_cart.id)
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(Cart).where(Cart.session_token == new_cart.session_token)
        )
        if existing is not None:
            return _load_cart_with_items(db, existing.id)
        raise


def merge_carts(db: Session, *, source_cart: Cart, target_cart: Cart) -> Cart:
    """Merge items from an anonymous cart into an authenticated user's active cart."""
    source_loaded = _load_cart_with_items(db, source_cart.id)
    target_loaded = _load_cart_with_items(db, target_cart.id)

    existing_by_product = {item.product_id: item for item in target_loaded.items}
    for src_item in list(source_loaded.items):
        product = src_item.product
        max_stock = product.inventory.sellable_quantity if product.inventory else 0
        if max_stock <= 0:
            continue

        if src_item.product_id in existing_by_product:
            target_item = existing_by_product[src_item.product_id]
            target_item.quantity = min(max_stock, target_item.quantity + src_item.quantity)
            target_item.unit_price = Decimal(product.price)
        else:
            db.add(
                CartItem(
                    cart_id=target_loaded.id,
                    product_id=src_item.product_id,
                    quantity=min(max_stock, src_item.quantity),
                    unit_price=Decimal(product.price),
                )
            )

    source_loaded.status = "abandoned"
    db.commit()
    return _load_cart_with_items(db, target_loaded.id)


def _get_validated_product(db: Session, product_id: int) -> Product:
    product = db.scalar(
        select(Product)
        .options(joinedload(Product.inventory))
        .where(Product.id == product_id, Product.is_active.is_(True))
    )
    if product is None:
        raise ResourceNotFoundError(
            f"Product {product_id} not found",
            details={"product_id": product_id},
        )
    return product


def add_item_to_cart(
    db: Session,
    *,
    cart: Cart,
    product_id: int,
    quantity: int,
) -> Cart:
    """Add quantity of a product to the cart while enforcing operational stock limits."""
    if quantity <= 0:
        raise DomainValidationError("Quantity must be greater than zero")

    product = _get_validated_product(db, product_id)
    available = product.inventory.sellable_quantity if product.inventory else 0

    existing_item = db.scalar(
        select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product.id)
    )
    desired_quantity = quantity + (existing_item.quantity if existing_item else 0)

    if desired_quantity > available:
        raise DomainValidationError(
            f"Insufficient stock for '{product.name}'. Requested {desired_quantity}, available {available}.",
            details={
                "product_id": product.id,
                "requested_quantity": desired_quantity,
                "available_stock": available,
            },
        )

    try:
        if existing_item is not None:
            existing_item.quantity = desired_quantity
            existing_item.unit_price = Decimal(product.price)
        else:
            db.add(
                CartItem(
                    cart_id=cart.id,
                    product_id=product.id,
                    quantity=desired_quantity,
                    unit_price=Decimal(product.price),
                )
            )
        db.commit()
    except IntegrityError:
        db.rollback()
        # Retry limpo caso 2 requisicoes simultaneas insiram o mesmo produto no carrinho
        retry_item = db.scalar(
            select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product.id)
        )
        if retry_item is None:
            raise
        new_qty = retry_item.quantity + quantity
        if new_qty > available:
            raise DomainValidationError(
                f"Insufficient stock for '{product.name}'. Requested {new_qty}, available {available}.",
                details={
                    "product_id": product.id,
                    "requested_quantity": new_qty,
                    "available_stock": available,
                },
            )
        retry_item.quantity = new_qty
        retry_item.unit_price = Decimal(product.price)
        db.commit()
    return _load_cart_with_items(db, cart.id)


def update_cart_item_quantity(
    db: Session,
    *,
    cart: Cart,
    product_id: int,
    quantity: int,
) -> Cart:
    """Set exact quantity for a product in the cart (quantity=0 removes the item)."""
    existing_item = db.scalar(
        select(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product_id)
    )
    if existing_item is None:
        raise ResourceNotFoundError(
            f"Product {product_id} is not in the cart",
            details={"product_id": product_id},
        )

    if quantity == 0:
        db.delete(existing_item)
        db.commit()
        return _load_cart_with_items(db, cart.id)

    product = _get_validated_product(db, product_id)
    available = product.inventory.sellable_quantity if product.inventory else 0
    if quantity > available:
        raise DomainValidationError(
            f"Insufficient stock for '{product.name}'. Requested {quantity}, available {available}.",
            details={
                "product_id": product.id,
                "requested_quantity": quantity,
                "available_stock": available,
            },
        )

    existing_item.quantity = quantity
    existing_item.unit_price = Decimal(product.price)
    db.commit()
    return _load_cart_with_items(db, cart.id)


def remove_item_from_cart(db: Session, *, cart: Cart, product_id: int) -> Cart:
    """Remove a product line item from the cart."""
    return update_cart_item_quantity(db, cart=cart, product_id=product_id, quantity=0)


def clear_cart(db: Session, *, cart: Cart) -> Cart:
    """Remove all items from the active cart."""
    loaded = _load_cart_with_items(db, cart.id)
    for item in list(loaded.items):
        db.delete(item)
    db.commit()
    return _load_cart_with_items(db, loaded.id)


def calculate_shipping_fee(subtotal: Decimal) -> Decimal:
    """Calculate simulated shipping fee (free above threshold, zero on empty cart)."""
    if subtotal <= Decimal("0.00"):
        return Decimal("0.00")
    if subtotal >= FREE_SHIPPING_THRESHOLD:
        return Decimal("0.00")
    return STANDARD_SHIPPING_FEE


def serialize_cart(cart: Cart) -> CartResponse:
    """Serialize ORM Cart with exact Decimal totals."""
    items_payload: list[CartItemResponse] = []
    subtotal = Decimal("0.00")
    total_items = 0

    for item in sorted(cart.items, key=lambda ci: ci.id):
        unit_price = Decimal(item.unit_price).quantize(Decimal("0.01"))
        line_total = (unit_price * item.quantity).quantize(Decimal("0.01"))
        subtotal += line_total
        total_items += item.quantity
        available = item.product.inventory.sellable_quantity if item.product.inventory else 0

        items_payload.append(
            CartItemResponse(
                product_id=item.product_id,
                sku=item.product.sku,
                name=item.product.name,
                slug=item.product.slug,
                image_url=item.product.image_url,
                quantity=item.quantity,
                unit_price=unit_price,
                line_total=line_total,
                available_stock=available,
            )
        )

    shipping_fee = calculate_shipping_fee(subtotal)
    total_amount = (subtotal + shipping_fee).quantize(Decimal("0.01"))

    return CartResponse(
        cart_token=cart.session_token,
        status=cart.status,
        user_id=cart.user_id,
        total_items=total_items,
        subtotal=subtotal.quantize(Decimal("0.01")),
        shipping_fee=shipping_fee,
        free_shipping_threshold=FREE_SHIPPING_THRESHOLD,
        total_amount=total_amount,
        items=items_payload,
    )
