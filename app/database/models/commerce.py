"""Modelos ORM de carrinho, pedidos e reservas de produto."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedString, EncryptedText

if TYPE_CHECKING:
    from app.database.models.catalog import Product
    from app.database.models.operations import Delivery, ExchangeRequest
    from app.database.models.users import Customer, User


class Cart(TimestampMixin, Base):
    """Carrinho do visitante ou da conta."""

    __tablename__ = "carts"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'converting', 'converted', 'abandoned')",
            name="ck_carts_valid_status",
        ),
        Index("ix_carts_user_status", "user_id", "status"),
        Index(
            "uq_carts_user_active",
            "user_id",
            unique=True,
            sqlite_where=text("user_id IS NOT NULL AND status = 'active'"),
            postgresql_where=text("user_id IS NOT NULL AND status = 'active'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_token: Mapped[str] = mapped_column(String(128), unique=True, index=True, nullable=False)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="active", index=True, nullable=False)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User | None"] = relationship(back_populates="carts")
    items: Mapped[list["CartItem"]] = relationship(
        back_populates="cart", cascade="all, delete-orphan"
    )
    orders: Mapped[list["Order"]] = relationship(back_populates="cart")


class CartItem(TimestampMixin, Base):
    """Line item within a shopping cart."""

    __tablename__ = "cart_items"
    __table_args__ = (
        UniqueConstraint("cart_id", "product_id", name="uq_cart_items_cart_product"),
        CheckConstraint("quantity > 0", name="ck_cart_items_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="ck_cart_items_unit_price_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    cart_id: Mapped[int] = mapped_column(
        ForeignKey("carts.id", ondelete="CASCADE"), index=True, nullable=False
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    # O cliente escolheu Encomendar, e nao Comprar
    on_request: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    request_note: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    cart: Mapped["Cart"] = relationship(back_populates="items")
    product: Mapped["Product"] = relationship(back_populates="cart_items")


class Order(TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint("subtotal >= 0", name="ck_orders_subtotal_non_negative"),
        CheckConstraint("shipping_fee >= 0", name="ck_orders_shipping_non_negative"),
        CheckConstraint("total_amount >= 0", name="ck_orders_total_non_negative"),
        CheckConstraint(
            "status IN ('pending', 'confirmed', 'preparing', 'shipped', 'delivered', 'cancelled')",
            name="ck_orders_valid_status",
        ),
        CheckConstraint(
            "payment_status IN ('simulated_paid', 'pay_on_pickup', 'pending', 'paid', 'failed', 'refunded')",
            name="ck_orders_valid_payment_status",
        ),
        CheckConstraint("discount_amount >= 0", name="ck_orders_discount_non_negative"),
        # A folga existe porque o SQLite guarda o valor como numero quebrado
        CheckConstraint(
            "ABS(total_amount - (subtotal + shipping_fee - discount_amount)) < 0.005", name="ck_orders_total_adds_up"
        ),
        UniqueConstraint("user_id", "idempotency_key", name="uq_orders_user_idempotency_key"),
        Index("ix_orders_created_at", "created_at"),
        Index("ix_orders_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_number: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    # Vazio quando a reserva do WhatsApp foi paga no balcao por quem nao tem conta
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    cart_id: Mapped[int | None] = mapped_column(
        ForeignKey("carts.id", ondelete="SET NULL"), index=True, nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="confirmed", index=True, nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    shipping_fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0.00"), nullable=False)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    shipping_address: Mapped[str] = mapped_column(Text, nullable=False)
    payment_method: Mapped[str] = mapped_column(String(40), default="simulated_pix", nullable=False)
    payment_status: Mapped[str] = mapped_column(String(40), default="simulated_paid", nullable=False)
    notes: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    # Quem recebe pode nao ser o dono da conta
    recipient_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    recipient_phone: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    coupon_code: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    # WhatsApp confirmado de quem usou o cupom: trocar o numero da conta depois nao libera outro uso
    coupon_phone: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    discount_amount: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), default=Decimal("0.00"), server_default="0", nullable=False
    )
    # Separado e aguardando o cliente no balcao; o status continua "preparing"
    ready_for_pickup_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # A encomenda chegou do fornecedor
    supplier_arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Ultimo dia para buscar e pagar na loja; vazio quando o pedido nao vence
    pickup_deadline: Mapped[date | None] = mapped_column(Date, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_reminder_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User | None"] = relationship(back_populates="orders")
    customer: Mapped["Customer | None"] = relationship(back_populates="orders")
    cart: Mapped["Cart | None"] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan"
    )
    deliveries: Mapped[list["Delivery"]] = relationship(back_populates="order")
    exchange_requests: Mapped[list["ExchangeRequest"]] = relationship(back_populates="order")


class OrderItem(TimestampMixin, Base):
    """Item do pedido com nome e preco do dia da compra: mudar o produto depois nao muda o pedido."""

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_quantity_positive"),
        CheckConstraint("unit_price >= 0", name="ck_order_items_unit_price_non_negative"),
        CheckConstraint("line_total >= 0", name="ck_order_items_line_total_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True, nullable=False
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    product_name: Mapped[str] = mapped_column(String(200), nullable=False)
    product_sku: Mapped[str] = mapped_column(String(64), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    line_total: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    # Unidades que nao sairam do estoque: a loja ainda vai buscar com o fornecedor
    on_request: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    request_note: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    request_days: Mapped[str | None] = mapped_column(String(60), nullable=True)

    order: Mapped["Order"] = relationship(back_populates="items")
    product: Mapped["Product"] = relationship(back_populates="order_items")


class Reservation(TimestampMixin, Base):
    __tablename__ = "reservations"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_reservations_quantity_positive"),
        CheckConstraint(
            "status IN ('active', 'expired', 'converted', 'cancelled', 'completed')",
            name="ck_reservations_valid_status",
        ),
        CheckConstraint("fulfillment IN ('pickup', 'delivery')", name="ck_reservations_valid_fulfillment"),
        Index("ix_reservations_status_expires", "status", "expires_at"),
        Index("ix_reservations_product_status", "product_id", "status"),
        Index("uq_reservations_idempotency_key", "idempotency_key", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    reservation_code: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    session_id: Mapped[str | None] = mapped_column(EncryptedString, index=True, nullable=True)
    customer_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    customer_phone: Mapped[str | None] = mapped_column(EncryptedString, index=True, nullable=True)
    payment_method: Mapped[str | None] = mapped_column(String(48), nullable=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), index=True, nullable=True
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    # "pickup": retira e paga na loja. "delivery": paga pelo site e recebe em casa. Vazio nas antigas
    fulfillment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # O preco combinado na hora da reserva
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active", index=True, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    product: Mapped["Product"] = relationship(back_populates="reservations")
    customer: Mapped["Customer | None"] = relationship(back_populates="reservations")
    user: Mapped["User | None"] = relationship(back_populates="reservations")
