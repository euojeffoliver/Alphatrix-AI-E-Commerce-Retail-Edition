"""Servico de carrinho para visitantes anonimos e clientes autenticados."""

from __future__ import annotations

import secrets
import threading
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, object_session

from app.database.models import Cart, CartItem, Order, OrderItem, PaymentTransaction, Product, ShippingZone, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.schemas.cart import CartItemResponse, CartResponse

FREE_SHIPPING_THRESHOLD = Decimal("299.90")
STANDARD_SHIPPING_FEE = Decimal("19.90")
# Acima disso a loja combina com o fornecedor antes de cobrar
MAX_ON_REQUEST = 20

_CART_LOCKS_GUARD = threading.Lock()
_CART_LOCKS: dict[int, threading.RLock] = {}


def _get_cart_lock(cart_id: int) -> threading.RLock:
    with _CART_LOCKS_GUARD:
        lock = _CART_LOCKS.get(cart_id)
        if lock is None:
            lock = threading.RLock()
            _CART_LOCKS[cart_id] = lock
        return lock


# Detalhe que o Mercado Pago usa para o Pix gerado e ainda nao pago (boleto usa pending_waiting_payment)
PIX_WAITING_DETAIL = "pending_waiting_transfer"


def is_awaiting_slow_payment(tx: PaymentTransaction | None) -> bool:
    """Boleto/Pix ja emitido ou pagamento em analise: o cliente ja agiu e o dinheiro pode chegar."""
    return tx is not None and (
        tx.status == "in_process"
        or (
            tx.status == "pending"
            and tx.status_detail in {"pending_waiting_payment", PIX_WAITING_DETAIL}
        )
    )


def list_unpaid_cart_orders(db: Session, cart_id: int) -> list[Order]:
    """Pedidos online deste carrinho ainda sem pagamento; um novo checkout pode reusa-los ou troca-los."""
    rows = db.execute(
        select(Order, PaymentTransaction)
        .outerjoin(PaymentTransaction, PaymentTransaction.order_id == Order.id)
        .where(
            Order.cart_id == cart_id,
            Order.status == "pending",
            Order.payment_status == "pending",
        )
        .order_by(Order.id.desc())
    ).all()
    return [order for order, tx in rows if not is_awaiting_slow_payment(tx)]


def _held_by_cart(db: Session, cart_id: int) -> dict[int, int]:
    """Unidades que o proprio carrinho ja separou em um pedido nao pago: seguem disponiveis para ele."""
    order_ids = [order.id for order in list_unpaid_cart_orders(db, cart_id)]
    if not order_ids:
        return {}
    rows = db.execute(
        select(OrderItem.product_id, func.sum(OrderItem.quantity))
        .where(
            OrderItem.order_id.in_(order_ids),
            OrderItem.product_id.is_not(None),
            # A encomenda nunca saiu do estoque
            OrderItem.on_request.is_(False),
        )
        .group_by(OrderItem.product_id)
    ).all()
    return {product_id: int(quantity) for product_id, quantity in rows}


def _available_for_cart(db: Session, cart_id: int, product: Product, *, on_request: bool = False) -> int:
    if on_request and product.available_on_request:
        return MAX_ON_REQUEST
    stock = product.inventory.sellable_quantity if product.inventory else 0
    return stock + _held_by_cart(db, cart_id).get(product.id, 0)


def remove_purchased_items(db: Session, order: Order) -> None:
    """Tira do carrinho o que foi pago, preservando o que o cliente acrescentou depois. Nao faz commit."""
    if order.cart_id is None:
        return
    bought: dict[int, int] = {}
    for line in order.items:
        if line.product_id is not None:
            bought[line.product_id] = bought.get(line.product_id, 0) + int(line.quantity)
    cart_items = db.scalars(
        select(CartItem)
        .join(Cart, Cart.id == CartItem.cart_id)
        .where(
            CartItem.cart_id == order.cart_id,
            CartItem.product_id.in_(bought),
            Cart.status == "active",
        )
        .with_for_update(of=CartItem)
        .execution_options(populate_existing=True)
    ).all()
    for item in cart_items:
        if item.quantity > bought[item.product_id]:
            item.quantity -= bought[item.product_id]
        else:
            db.delete(item)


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
        # Impede leitura de contagem do carrinho autenticado de outro usuario via token compartilhado
        stmt = select(Cart.id).where(Cart.session_token == cart_token, Cart.status == "active")
        if user is None:
            stmt = stmt.where(Cart.user_id.is_(None))
        else:
            stmt = stmt.where((Cart.user_id.is_(None)) | (Cart.user_id == user.id))
        cart_id = db.scalar(stmt.limit(1))
    if cart_id is None:
        return 0
    return int(
        db.scalar(
            select(func.coalesce(func.sum(CartItem.quantity), 0)).where(CartItem.cart_id == cart_id)
        )
        or 0
    )


def _cart_from_token(db: Session, cart_token: str | None, user: User | None) -> tuple[Cart | None, bool]:
    """Carrinho do visitante e se a chave ja pertence a outro carrinho, que ele nao pode usar."""
    if not cart_token:
        return None, False
    cart = db.scalar(
        select(Cart).where(Cart.session_token == cart_token, Cart.status == "active")
    )
    if cart is None:
        # Evita colisao de session_token com carrinhos ja convertidos/abandonados
        used = db.scalar(select(Cart.id).where(Cart.session_token == cart_token))
        return None, used is not None
    # Defesa BOLA: nunca permite acessar ou apropriar carrinho ja vinculado a outro usuario
    if cart.user_id is None or (user is not None and cart.user_id == user.id):
        return cart, False
    return None, True


def _cart_of_user(db: Session, user: User | None) -> Cart | None:
    if user is None:
        return None
    return db.scalar(
        select(Cart)
        .where(Cart.user_id == user.id, Cart.status == "active")
        .order_by(Cart.updated_at.desc())
    )


def _new_cart(db: Session, session_token: str, user: User | None) -> Cart:
    """Cria o carrinho. Se outra aba criou primeiro, usa o que ja existe."""
    user_id = user.id if user is not None else None
    try:
        cart = Cart(session_token=session_token, user_id=user_id, status="active")
        db.add(cart)
        db.commit()
        return cart
    except IntegrityError:
        db.rollback()
    if (existing := _cart_of_user(db, user)) is not None:
        return existing
    free = Cart.user_id.is_(None)
    existing = db.scalar(
        select(Cart).where(
            Cart.session_token == session_token,
            Cart.status == "active",
            free if user is None else (free | (Cart.user_id == user.id)),
        )
    )
    if existing is not None:
        return existing
    cart = Cart(session_token=_generate_cart_token(), user_id=user_id, status="active")
    db.add(cart)
    db.commit()
    return cart


def get_or_create_active_cart(
    db: Session,
    *,
    cart_token: str | None = None,
    user: User | None = None,
) -> Cart:
    token_cart, token_conflict = _cart_from_token(db, cart_token, user)
    user_cart = _cart_of_user(db, user)

    # Se o cliente logou com itens no carrinho anonimo, fazemos o merge automaticamente
    if user is not None and token_cart is not None:
        if user_cart is None:
            token_cart.user_id = user.id
            db.commit()
        elif token_cart.id != user_cart.id:
            merge_carts(db, source_cart=token_cart, target_cart=user_cart)

    cart = user_cart or token_cart
    if cart is None:
        token = _generate_cart_token() if (token_conflict or not cart_token) else cart_token
        cart = _new_cart(db, token, user)
    return _load_cart_with_items(db, cart.id)


def get_cart_to_show(db: Session, *, cart_token: str | None, user: User | None) -> Cart:
    """Carrinho para mostrar. O visitante que ainda nao pos nada recebe um vazio, que nao vai para o banco."""
    if user is None:
        existing, token_conflict = _cart_from_token(db, cart_token, None)
        if existing is None:
            token = _generate_cart_token() if (token_conflict or not cart_token) else cart_token
            return Cart(session_token=token, status="active")
    return get_or_create_active_cart(db, cart_token=cart_token, user=user)


def merge_carts(db: Session, *, source_cart: Cart, target_cart: Cart) -> Cart:
    """Quem monta o carrinho e so depois entra na conta nao perde os itens."""
    source_loaded = _load_cart_with_items(db, source_cart.id)
    target_loaded = _load_cart_with_items(db, target_cart.id)

    existing_by_product = {item.product_id: item for item in target_loaded.items}
    for src_item in list(source_loaded.items):
        product = src_item.product
        max_stock = _available_for_cart(db, target_loaded.id, product, on_request=src_item.on_request)
        if max_stock <= 0:
            continue

        if src_item.product_id in existing_by_product:
            target_item = existing_by_product[src_item.product_id]
            target_item.quantity = min(max_stock, target_item.quantity + src_item.quantity)
            target_item.unit_price = Decimal(product.price)
            if src_item.on_request:
                # Vale a escolha mais nova, sem somar com uma encomenda antiga da conta
                target_item.quantity = min(max_stock, src_item.quantity)
                target_item.on_request = True
                target_item.request_note = src_item.request_note
        else:
            db.add(
                CartItem(
                    cart_id=target_loaded.id,
                    product_id=src_item.product_id,
                    quantity=min(max_stock, src_item.quantity),
                    unit_price=Decimal(product.price),
                    on_request=src_item.on_request,
                    request_note=src_item.request_note,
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
            "Produto não encontrado.",
            details={"product_id": product_id},
        )
    return product


def _sweep_expired_reservations(db: Session, *, product_id: int | None = None) -> None:
    from app.services.operations_service import expire_overdue_reservations

    expire_overdue_reservations(db, product_id=product_id, commit=True)


def add_item_to_cart(
    db: Session,
    *,
    cart: Cart,
    product_id: int,
    quantity: int,
) -> Cart:
    """Soma o produto ao carrinho, ate o limite do que ha em estoque.

    Dois cliques ao mesmo tempo somam na mesma linha em vez de criar o item duas vezes.
    """
    if quantity <= 0:
        raise DomainValidationError("A quantidade precisa ser maior que zero.")

    _sweep_expired_reservations(db, product_id=product_id)
    with _get_cart_lock(cart.id):
        product = _get_validated_product(db, product_id)
        available = _available_for_cart(db, cart.id, product)

        existing_item = db.scalar(
            select(CartItem)
            .where(CartItem.cart_id == cart.id, CartItem.product_id == product.id)
            .with_for_update()
        )
        desired_quantity = quantity + (existing_item.quantity if existing_item else 0)

        if desired_quantity > available and product.available_on_request:
            # Encomenda so com o cliente aceitando o prazo, no botao Encomendar
            raise DomainValidationError(
                f"{product.name} está sem estoque e é vendido sob encomenda. "
                "Para pedir, use o botão Encomendar na página do produto.",
                details={"product_id": product.id, "on_request": True},
            )
        if desired_quantity > available:
            raise DomainValidationError(
                f"Só temos {available} un. de {product.name} em estoque.",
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
            retry_item = db.scalar(
                select(CartItem)
                .where(CartItem.cart_id == cart.id, CartItem.product_id == product.id)
                .with_for_update()
            )
            if retry_item is None:
                raise
            new_qty = retry_item.quantity + quantity
            if new_qty > available:
                raise DomainValidationError(
                    f"Só temos {available} un. de {product.name} em estoque.",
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


def put_on_request_in_cart(
    db: Session, *, cart: Cart, product_id: int, quantity: int, note: str | None
) -> Cart:
    """Coloca a encomenda no carrinho. Encomendar de novo troca a quantidade e o detalhe, em vez de somar."""
    with _get_cart_lock(cart.id):
        product = _get_validated_product(db, product_id)
        if not product.available_on_request:
            raise DomainValidationError(
                f"{product.name} voltou ao estoque. Atualize a página para comprar."
                if product.on_request
                else f"{product.name} não está disponível sob encomenda.",
            )
        if quantity > MAX_ON_REQUEST:
            raise DomainValidationError(f"Cada encomenda aceita até {MAX_ON_REQUEST} unidades. Para mais, fale com a loja.")
        # Quem errou o clique ou voltou para mudar o detalhe fica com uma linha so
        db.execute(delete(CartItem).where(CartItem.cart_id == cart.id, CartItem.product_id == product.id))
        db.add(
            CartItem(
                cart_id=cart.id,
                product_id=product.id,
                quantity=quantity,
                unit_price=Decimal(product.price),
                on_request=True,
                request_note=note,
            )
        )
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise DomainValidationError("O carrinho mudou agora há pouco. Tente de novo.") from exc
        return _load_cart_with_items(db, cart.id)


def update_cart_item_quantity(
    db: Session,
    *,
    cart: Cart,
    product_id: int,
    quantity: int,
) -> Cart:
    _sweep_expired_reservations(db, product_id=product_id)
    with _get_cart_lock(cart.id):
        existing_item = db.scalar(
            select(CartItem)
            .where(CartItem.cart_id == cart.id, CartItem.product_id == product_id)
            .with_for_update()
        )
        if existing_item is None:
            raise ResourceNotFoundError(
                "Este produto não está mais no carrinho.",
                details={"product_id": product_id},
            )

        if quantity == 0:
            db.delete(existing_item)
            db.commit()
            return _load_cart_with_items(db, cart.id)

        product = _get_validated_product(db, product_id)
        available = _available_for_cart(db, cart.id, product, on_request=existing_item.on_request)
        if quantity > available:
            raise DomainValidationError(
                f"Cada encomenda aceita até {available} unidades."
                if existing_item.on_request and product.available_on_request
                else f"Só temos {available} un. de {product.name} em estoque.",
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
    return update_cart_item_quantity(db, cart=cart, product_id=product_id, quantity=0)


def clear_cart(db: Session, *, cart: Cart) -> Cart:
    loaded = _load_cart_with_items(db, cart.id)
    for item in list(loaded.items):
        db.delete(item)
    db.commit()
    return _load_cart_with_items(db, loaded.id)


def calculate_shipping_fee(subtotal: Decimal) -> Decimal:
    """Frete da loja: gratis acima do valor definido e zero com o carrinho vazio."""
    if subtotal <= Decimal("0.00"):
        return Decimal("0.00")
    if subtotal >= FREE_SHIPPING_THRESHOLD:
        return Decimal("0.00")
    return STANDARD_SHIPPING_FEE


def db_has_zones(db: Session) -> bool:
    """A loja cadastrou frete por faixa de CEP?"""
    return db.scalar(select(ShippingZone.id).limit(1)) is not None


def serialize_cart(cart: Cart, db: Session | None = None) -> CartResponse:
    """Carrinho com frete e total. `db` so faz falta no carrinho vazio, que ainda nao esta no banco."""
    items_payload: list[CartItemResponse] = []
    subtotal = Decimal("0.00")
    total_items = 0
    session = object_session(cart) or db
    held = _held_by_cart(session, cart.id) if session is not None and cart.id is not None else {}

    for item in sorted(cart.items, key=lambda ci: ci.id):
        unit_price = Decimal(item.unit_price).quantize(Decimal("0.01"))
        line_total = (unit_price * item.quantity).quantize(Decimal("0.01"))
        subtotal += line_total
        total_items += item.quantity
        available = item.product.inventory.sellable_quantity if item.product.inventory else 0
        available += held.get(item.product_id, 0)
        waits_supplier = item.on_request and item.product.available_on_request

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
                available_stock=MAX_ON_REQUEST if waits_supplier else available,
                on_request=waits_supplier,
                on_request_days=item.product.on_request_days if waits_supplier else None,
                request_note=item.request_note,
            )
        )

    by_cep = session is not None and db_has_zones(session)
    shipping_fee = Decimal("0.00") if by_cep else calculate_shipping_fee(subtotal)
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
        shipping_by_cep=by_cep,
        items=items_payload,
    )
