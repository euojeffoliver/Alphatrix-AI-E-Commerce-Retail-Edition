"""Checkout (retirada na loja / entrega) e gestao de pedidos com baixa transacional de estoque."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.database.models import (
    Cart,
    CartItem,
    Customer,
    Inventory,
    Order,
    OrderItem,
    PaymentTransaction,
    PendingOrderNotice,
    User,
)
from app.exceptions import (
    AlphatrixBaseError,
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ResourceNotFoundError,
)
from app.schemas.order import (
    CheckoutRequest,
    OrderItemResponse,
    OrderListResponse,
    OrderResponse,
    is_pickup_address,
)
from app.services.cart_service import (
    get_or_create_active_cart,
    list_unpaid_cart_orders,
)
from app.services import mercadopago_connection, mercadopago_service
from app.services.pickup_deadline_service import check_open_pickups, pickup_deadline_from_today
from app.services.order_admin_service import STATUS_LABELS, display_status, order_steps
from app.services.order_messages import is_pickup_order
from app.services.order_notice_queue import NEW_ORDER_STAFF, deliver_notices, queue_new_order
from app.services.pricing_service import OrderPricing, price_order
from app.services.rbac_service import is_admin_role
from app.services.store_config_service import get_store_settings_snapshot

logger = logging.getLogger(__name__)

# Com menos tempo que isto no link, e melhor gerar um pedido novo
_MIN_LINK_TIME_LEFT = timedelta(minutes=5)

def _generate_order_number() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    suffix = secrets.token_hex(3).upper()
    return f"AX-{stamp}-{suffix}"


def _ensure_customer_profile(
    db: Session,
    user: User,
    delivery_address: str | None,
    *,
    customer_name: str | None = None,
    customer_phone: str | None = None,
) -> Customer:
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is None:
        customer = Customer(
            user_id=user.id,
            name=customer_name or user.full_name,
            email=user.email,
            phone=customer_phone,
            address=delivery_address,
        )
        db.add(customer)
        db.flush()
    else:
        if customer_name and not customer.name:
            customer.name = customer_name
        if customer_phone:
            customer.phone = customer_phone
        if delivery_address and (not customer.address or is_pickup_address(customer.address)):
            customer.address = delivery_address
    return customer


def serialize_order(
    order: Order,
    *,
    staff_notification: dict[str, Any] | None = None,
    checkout_url: str | None = None,
    payment_provider: str | None = None,
    payment_environment: str | None = None,
) -> OrderResponse:
    return OrderResponse(
        id=order.id,
        order_number=order.order_number,
        user_id=order.user_id,
        status=order.status,
        payment_method=order.payment_method,
        payment_status=order.payment_status,
        subtotal=Decimal(order.subtotal).quantize(Decimal("0.01")),
        shipping_fee=Decimal(order.shipping_fee).quantize(Decimal("0.01")),
        discount_amount=Decimal(order.discount_amount or 0).quantize(Decimal("0.01")),
        coupon_code=order.coupon_code,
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
                on_request=item.on_request,
                request_note=item.request_note,
                request_days=item.request_days,
            )
            for item in order.items
        ],
        staff_notification=staff_notification,
        checkout_url=checkout_url,
        payment_provider=payment_provider,
        payment_environment=payment_environment,
        status_label=STATUS_LABELS.get(display_status(order), order.status),
        is_pickup=is_pickup_order(order),
        steps=order_steps(order),
        pickup_deadline=order.pickup_deadline,
    )


def _build_order_notes(
    payload: CheckoutRequest, *, customer: Customer, user: User, is_store_pickup: bool
) -> str | None:
    if not is_store_pickup:
        return payload.delivery_note
    parts = [f"Retirada na loja | Cliente: {payload.customer_name or customer.name or user.full_name}"]
    phone = payload.customer_phone or customer.phone
    if phone:
        parts.append(f"Telefone: {phone}")
    if payload.notes:
        # O " | " separa os campos do sistema; no recado do cliente ele nao pode aparecer
        parts.append(payload.notes.replace("|", "/"))
    return " | ".join(parts)


def _payment_transaction(db: Session, order: Order) -> PaymentTransaction | None:
    model = PaymentTransaction
    return db.scalar(select(model).where(model.order_id == order.id))


def _can_reuse_order(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    cart: Cart,
    payment_method: str,
    shipping_address: str,
    pricing: OrderPricing,
) -> bool:
    """O pedido aberto ainda descreve exatamente este carrinho e o link dele continua valendo?"""
    tx = _payment_transaction(db, order)
    conn = mercadopago_service.get_active_mp_connection(db)
    if tx is None or not tx.checkout_url or conn is None:
        return False
    link_ends_at = mercadopago_service.as_utc(order.created_at) + timedelta(
        minutes=settings.mercadopago_order_ttl_minutes
    )
    same_seller = (tx.raw_metadata_json or {}).get("mp_user_id") == conn.mp_user_id
    same_environment = tx.environment == ("sandbox" if conn.sandbox_enabled else "production")
    ordered = {(it.product_id, int(it.quantity), Decimal(it.unit_price), it.request_note) for it in order.items}
    wanted = {
        (it.product_id, int(it.quantity), Decimal(it.product.price).quantize(Decimal("0.01")), it.request_note)
        for it in cart.items
    }
    return (
        same_seller
        and same_environment
        and link_ends_at - datetime.now(timezone.utc) > _MIN_LINK_TIME_LEFT
        and order.payment_method == payment_method
        and order.shipping_address == shipping_address
        and order.coupon_code == pricing.coupon_code
        and Decimal(order.total_amount) == pricing.total
        and ordered == wanted
    )


def _resolve_unpaid_orders(
    db: Session,
    settings: Settings,
    *,
    cart: Cart,
    payment_method: str,
    shipping_address: str,
    pricing: OrderPricing,
    wuzapi_transport: Any,
    mp_transport: Any,
) -> Order | None:
    """O carrinho sobrevive ao checkout: reusa o pedido aberto igual ou cancela o que ficou para tras."""
    reusable: Order | None = None
    for order in list_unpaid_cart_orders(db, cart.id):
        order_number = order.order_number
        try:
            # O cliente pode ter pago sem que o aviso tenha chegado ainda
            mercadopago_service.sync_order_payment(
                db,
                settings,
                order=order,
                wuzapi_transport=wuzapi_transport,
                mp_transport=mp_transport,
            )
        except (AlphatrixBaseError, httpx.HTTPError, ValueError) as exc:
            db.rollback()
            logger.warning("Nao foi possivel consultar o pedido %s: %s", order_number, type(exc).__name__)
        db.refresh(order)
        if order.payment_status == "paid":
            raise DomainValidationError(
                f"O pedido {order_number} já foi pago. Confira em Meus Pedidos antes de comprar de novo."
            )
        if reusable is None and _can_reuse_order(
            db,
            settings,
            order=order,
            cart=cart,
            payment_method=payment_method,
            shipping_address=shipping_address,
            pricing=pricing,
        ):
            reusable = order
            continue
        try:
            mercadopago_service.close_order_preference(
                db, settings, order=order, transport=mp_transport
            )
        except (AlphatrixBaseError, httpx.HTTPError, ValueError) as exc:
            db.rollback()
            logger.warning("Link do pedido %s nao foi fechado: %s", order_number, type(exc).__name__)
        mercadopago_service.cancel_unpaid_order(
            db,
            order.id,
            tx_detail="replaced_by_new_checkout",
            audit_action="order.replaced_by_new_checkout",
            actor_channel="storefront",
        )
    return reusable


def _require_allowed_payment(db: Session, settings: Settings, payment_method: str) -> bool:
    """Recusa a forma de pagamento que a loja nao pode usar agora. Devolve se e Mercado Pago."""
    if settings.app_env == "production" and (
        payment_method.startswith("simulated_")
        or payment_method == "mercadopago_sandbox"
    ):
        # Em producao, bloqueia pagamentos simulados/sandbox para evitar pedidos confirmados sem cobranca real
        raise DomainValidationError(
            "Métodos de pagamento simulados ou sandbox não são permitidos em produção.",
            details={"payment_method": payment_method},
        )
    is_mercadopago = payment_method in {
        "mercadopago_sandbox",
        "mercadopago_pix",
        "mercadopago_checkout",
    }
    if is_mercadopago:
        mp_ready = mercadopago_connection.is_mercadopago_checkout_ready(db)
        if not mp_ready["ready"]:
            raise ConfigurationError(
                "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
            )
        if settings.app_env == "production" and mp_ready["sandbox_enabled"]:
            raise DomainValidationError(
                "A conexão Mercado Pago está em Modo Sandbox; desative o Sandbox e use credenciais de Produção para cobrar em APP_ENV=production."
            )
    return is_mercadopago


def _order_from_same_click(db: Session, user: User, idempotency_key: str) -> OrderResponse | None:
    """O mesmo envio de novo (toque duplo, internet caindo) devolve o pedido que ja nasceu."""
    existing_order = (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.user_id == user.id, Order.idempotency_key == idempotency_key)
        )
        .unique()
        .first()
    )
    if existing_order is not None and existing_order.status == "cancelled":
        # A pagina ficou aberta e o pedido venceu: o link antigo nao serve, entao nasce outro
        existing_order.idempotency_key = None
        if (old_tx := _payment_transaction(db, existing_order)) is not None:
            old_tx.idempotency_key = None
        db.commit()
    elif existing_order is not None:
        existing_tx = (
            db.scalar(
                select(PaymentTransaction).where(
                    PaymentTransaction.order_id == existing_order.id
                )
            )
            if existing_order.payment_method
            in {"mercadopago_sandbox", "mercadopago_pix", "mercadopago_checkout"}
            else None
        )
        return serialize_order(
            existing_order,
            checkout_url=existing_tx.checkout_url if existing_tx else None,
            payment_provider="mercadopago" if existing_tx else None,
            payment_environment=existing_tx.environment if existing_tx else None,
        )
    return None


def _take_stock(db: Session, items: list[CartItem]) -> tuple[Decimal, list[dict[str, Any]]]:
    """Baixa o estoque de cada item e devolve o subtotal e as linhas do pedido. Sem estoque, desfaz tudo.

    So o item que o cliente encomendou passa sem estoque: quem clicou em Comprar nunca vira encomenda sozinho.
    """
    subtotal = Decimal("0.00")
    order_line_specs: list[dict[str, Any]] = []

    for item in items:
        product = item.product
        if not product.is_active:
            db.rollback()
            raise DomainValidationError(
                f"{product.name} não está mais à venda. Tire do carrinho para continuar.",
                details={"product_id": product.id},
            )

        # Desconta so se ainda houver saldo: dois clientes nao levam a mesma ultima peca
        stock_update = db.execute(
            update(Inventory)
            .where(
                Inventory.product_id == product.id,
                (Inventory.quantity_available - Inventory.quantity_reserved) >= item.quantity,
            )
            .values(quantity_available=Inventory.quantity_available - item.quantity)
        )
        on_request = stock_update.rowcount != 1 and item.on_request and product.available_on_request
        if stock_update.rowcount != 1 and not on_request:
            db.rollback()
            inv = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
            available = inv.sellable_quantity if inv is not None else 0
            raise DomainValidationError(
                f"Só temos {available} un. de {product.name} em estoque.",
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
            {
                "product_id": product.id,
                "product_name": product.name,
                "product_sku": product.sku,
                "quantity": item.quantity,
                "unit_price": unit_price,
                "line_total": line_total,
                "on_request": on_request,
                "request_note": item.request_note,
                "request_days": product.on_request_days if on_request else None,
            }
        )
    return subtotal, order_line_specs


def _open_payment_link(
    db: Session,
    settings: Settings,
    order: Order,
    *,
    cart: Cart,
    payer_email: str,
    back_base_url: str,
    notification_url: str | None,
    transport: Any,
) -> PaymentTransaction:
    """Cria o link do Mercado Pago. Se falhar, cancela o pedido e devolve estoque e carrinho."""
    try:
        return mercadopago_service.create_mercadopago_preference_for_order(
            db,
            settings,
            order=order,
            payer_email=payer_email,
            back_base_url=back_base_url,
            notification_url=notification_url,
            transport=transport,
        )
    except Exception:
        db.rollback()
        mercadopago_service.restore_order_inventory(db, order)
        order.status = "cancelled"
        order.payment_status = "failed"
        db.execute(update(Cart).where(Cart.id == cart.id).values(status="active"))
        db.commit()
        raise


@dataclass(frozen=True)
class _Purchase:
    """O que o cliente escolheu no checkout, ja conferido."""

    user: User
    payload: CheckoutRequest
    address: str
    is_store_pickup: bool
    is_mercadopago: bool
    idempotency_key: str | None

    def price(self, db: Session, subtotal: Decimal, **options: Any) -> OrderPricing:
        return price_order(
            db,
            subtotal=subtotal,
            is_store_pickup=self.is_store_pickup,
            cep=self.payload.shipping_cep or self.address,
            coupon_code=self.payload.coupon_code,
            customer=self.user,
            **options,
        )

    def customer(self, db: Session) -> Customer:
        return _ensure_customer_profile(
            db,
            self.user,
            None if self.is_store_pickup else self.address,
            customer_name=self.payload.customer_name,
            customer_phone=self.payload.customer_phone,
        )

    def contact(self, customer: Customer) -> dict[str, Any]:
        """Observacoes, nome e telefone que vao no pedido."""
        return {
            "notes": _build_order_notes(
                self.payload, customer=customer, user=self.user, is_store_pickup=self.is_store_pickup
            ),
            "recipient_name": self.payload.customer_name or customer.name or self.user.full_name,
            "recipient_phone": self.payload.customer_phone or customer.phone,
        }


def _shipping_address(db: Session, payload: CheckoutRequest, *, is_store_pickup: bool) -> str:
    if not is_store_pickup:
        return payload.shipping_address or "Entrega"
    store_addr = (get_store_settings_snapshot(db).get("address") or "").strip()
    return payload.shipping_address or (
        f"Retirada na loja — {store_addr}" if store_addr else "Retirada presencial na loja"
    )


def _filled_cart(db: Session, *, user: User, cart_token: str | None) -> Cart:
    cart = get_or_create_active_cart(db, cart_token=cart_token, user=user)
    if not cart.items:
        raise DomainValidationError("Seu carrinho está vazio. Se você acabou de comprar, veja em Meus Pedidos.")
    return cart


def _with_payment_link(order: Order, tx: PaymentTransaction) -> OrderResponse:
    return serialize_order(
        order,
        checkout_url=tx.checkout_url,
        payment_provider="mercadopago",
        payment_environment=tx.environment,
    )


def _use_open_order(db: Session, order: Order, purchase: _Purchase) -> OrderResponse:
    """O pedido aberto ja serve: atualiza o contato e devolve o mesmo link de pagamento."""
    for field, value in purchase.contact(purchase.customer(db)).items():
        setattr(order, field, value)
    db.commit()
    tx = _payment_transaction(db, order)
    assert tx is not None
    return _with_payment_link(order, tx)


def _lock_cart(db: Session, cart: Cart) -> None:
    """Impede dois checkouts simultaneos sobre o mesmo carrinho."""
    cart_lock = db.execute(
        update(Cart)
        .where(Cart.id == cart.id, Cart.status == "active")
        .values(status="converting")
    )
    if cart_lock.rowcount != 1:
        db.rollback()
        raise DomainValidationError("Este pedido já está sendo feito. Confira em Meus Pedidos.")
    # O carrinho volta a ficar ativo no checkout online: outra aba pode ter criado o pedido agora
    if list_unpaid_cart_orders(db, cart.id):
        db.rollback()
        raise DomainValidationError("Já existe um checkout em andamento para este carrinho. Tente de novo.")


def _write_order(
    db: Session, purchase: _Purchase, cart: Cart, items: list[CartItem]
) -> tuple[Order, list[PendingOrderNotice]]:
    """Baixa o estoque e grava pedido, itens, carrinho e avisos. Quem chama faz o commit."""
    subtotal, lines = _take_stock(db, items)
    pricing = purchase.price(db, subtotal, lock_coupon=True)
    online, user = purchase.is_mercadopago, purchase.user
    if not online and any(line["on_request"] for line in lines):
        # A loja so procura o fornecedor com o pagamento garantido
        raise DomainValidationError("A encomenda é paga pelo site. Escolha o pagamento online ou tire o item do carrinho.")
    if purchase.is_store_pickup and not online:
        check_open_pickups(db, user, lock=True)
    paid_now = "pay_on_pickup" if purchase.is_store_pickup else "simulated_paid"
    payment_status = "pending" if online else paid_now
    customer = purchase.customer(db)
    order = Order(
        order_number=_generate_order_number(),
        idempotency_key=purchase.idempotency_key,
        user_id=user.id,
        customer_id=customer.id,
        cart_id=cart.id,
        status="pending" if online else "confirmed",
        subtotal=subtotal,
        shipping_fee=pricing.shipping_fee,
        discount_amount=pricing.discount,
        coupon_code=pricing.coupon_code,
        coupon_phone=user.phone if pricing.coupon_code and user.phone_verified_at else None,
        pickup_deadline=pickup_deadline_from_today(db) if payment_status == "pay_on_pickup" else None,
        total_amount=pricing.total,
        shipping_address=purchase.address,
        payment_method=purchase.payload.payment_method,
        payment_status=payment_status,
        **purchase.contact(customer),
    )
    db.add(order)
    db.flush()
    db.add_all(OrderItem(order_id=order.id, **line) for line in lines)
    # No pagamento online os itens so saem do carrinho quando o pagamento for aprovado
    db.execute(update(Cart).where(Cart.id == cart.id).values(status="active" if online else "converted"))
    # Online, a equipe so e avisada quando o pagamento for aprovado
    return order, [] if online else queue_new_order(db, order)


def _order_with_items(db: Session, *conditions: Any, **options: Any) -> Order | None:
    query = select(Order).options(joinedload(Order.items)).where(*conditions).execution_options(**options)
    return db.scalars(query).unique().first()


def place_order(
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
    """Transforma o carrinho em pedido.

    O caminho e sempre o mesmo:
    1. clique repetido devolve o pedido que ja existe;
    2. limite, cupom e CEP sao conferidos antes de mexer em qualquer coisa;
    3. pedido aberto do mesmo carrinho e reaproveitado;
    4. estoque e pedido sao gravados juntos: ou entra tudo, ou nada;
    5. compra online ganha o link de pagamento, e a retirada avisa a equipe.
    """
    resolved_settings = settings or get_settings()
    is_mercadopago = _require_allowed_payment(db, resolved_settings, payload.payment_method)

    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    if cleaned_idem is not None and (same := _order_from_same_click(db, user, cleaned_idem)) is not None:
        return same

    from app.services.operations_service import expire_overdue_reservations

    expire_overdue_reservations(db, commit=True)
    cart = _filled_cart(db, user=user, cart_token=cart_token)
    is_store_pickup = payload.fulfillment_mode == "store_pickup" or payload.payment_method.startswith("pickup_")
    purchase = _Purchase(
        user=user,
        payload=payload,
        address=_shipping_address(db, payload, is_store_pickup=is_store_pickup),
        is_store_pickup=is_store_pickup,
        is_mercadopago=is_mercadopago,
        idempotency_key=cleaned_idem,
    )

    # Confere limite, cupom e CEP antes de mexer em qualquer pedido aberto
    if is_store_pickup and not is_mercadopago:
        check_open_pickups(db, user)
    pricing = purchase.price(
        db,
        sum(
            (Decimal(it.product.price).quantize(Decimal("0.01")) * it.quantity for it in cart.items),
            Decimal("0.00"),
        ),
        ignore_orders=[order.id for order in list_unpaid_cart_orders(db, cart.id)],
    )
    reusable_order = _resolve_unpaid_orders(
        db,
        resolved_settings,
        cart=cart,
        payment_method=payload.payment_method,
        shipping_address=purchase.address,
        pricing=pricing,
        wuzapi_transport=wuzapi_transport,
        mp_transport=mp_transport,
    )
    if reusable_order is not None:
        return _use_open_order(db, reusable_order, purchase)

    cart = _filled_cart(db, user=user, cart_token=cart_token)
    # Ordena itens por product_id para evitar deadlocks em compras concorrentes com multiplos itens
    ordered_items = sorted(cart.items, key=lambda ci: ci.product_id)
    _lock_cart(db, cart)
    try:
        order, notices = _write_order(db, purchase, cart, ordered_items)
        db.commit()
    except IntegrityError:
        db.rollback()
        if cleaned_idem is not None:
            same_click = _order_with_items(db, Order.user_id == user.id, Order.idempotency_key == cleaned_idem)
            if same_click is not None:
                return serialize_order(same_click)
        raise DomainValidationError("O carrinho mudou agora há pouco. Tente de novo.")
    except Exception:
        db.rollback()
        raise

    loaded_order = _order_with_items(db, Order.id == order.id, populate_existing=True)
    assert loaded_order is not None
    if is_mercadopago:
        tx = _open_payment_link(
            db,
            resolved_settings,
            loaded_order,
            cart=cart,
            payer_email=user.email,
            back_base_url=back_base_url,
            notification_url=notification_url,
            transport=mp_transport,
        )
        return _with_payment_link(loaded_order, tx)

    sent = deliver_notices(db, resolved_settings, notices, wuzapi_transport=wuzapi_transport)
    # Sem resultado: o aviso esta gravado e o processo de fundo envia
    return serialize_order(loaded_order, staff_notification=sent.get(NEW_ORDER_STAFF, {}))


def list_user_orders(db: Session, *, user: User) -> OrderListResponse:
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
    # Pedidos pendentes levam o link do checkout para o cliente poder tentar pagar de novo
    pending_ids = [o.id for o in orders if o.status == "pending" and o.payment_status == "pending"]
    checkout_urls: dict[int, str | None] = {}
    if pending_ids:
        tx_model = PaymentTransaction
        checkout_urls = {
            order_id: url
            for order_id, url in db.execute(
                select(tx_model.order_id, tx_model.checkout_url).where(tx_model.order_id.in_(pending_ids))
            ).all()
        }
    return OrderListResponse(
        total=len(orders),
        items=[serialize_order(o, checkout_url=checkout_urls.get(o.id)) for o in orders],
    )


def get_order_by_number(db: Session, *, order_number: str, user: User) -> OrderResponse:
    """So o dono do pedido ou um administrador consegue ver."""
    order = db.scalar(
        select(Order)
        .options(joinedload(Order.items))
        .where(Order.order_number == order_number.strip().upper())
    )
    if order is None:
        raise ResourceNotFoundError(
            "Pedido não encontrado.",
            details={"order_number": order_number},
        )
    if order.user_id != user.id and not is_admin_role(user.role):
        raise AuthorizationError("Este pedido é de outra conta.")

    return serialize_order(order)
