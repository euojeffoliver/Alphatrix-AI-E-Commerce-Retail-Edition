"""Tabelas de categorias, produtos e estoque."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, CheckConstraint, ForeignKey, Index, Integer, Numeric, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.database.models.commerce import CartItem, OrderItem, Reservation
    from app.database.models.operations import ExchangeRequest
    from app.database.models.retail_catalog import (
        ApprovalRequest,
        ProductAttribute,
        ProductImage,
        ProductPrice,
        ProductVariant,
        ProductVersion,
    )


WORKFLOW_STATES = (
    "DRAFT",
    "PROCESSING",
    "PENDING_APPROVAL",
    "APPROVED",
    "PUBLISHED",
    "REJECTED",
    "FAILED",
    "CANCELLED",
)


class Category(TimestampMixin, Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    slug: Mapped[str] = mapped_column(String(140), unique=True, index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"), index=True, nullable=True
    )
    display_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    banner_image_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    products: Mapped[list["Product"]] = relationship(back_populates="category")


class Product(TimestampMixin, Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_products_price_non_negative"),
        CheckConstraint(
            "workflow_status IN ('DRAFT', 'PROCESSING', 'PENDING_APPROVAL', 'APPROVED', 'PUBLISHED', 'REJECTED', 'FAILED', 'CANCELLED')",
            name="ck_products_valid_workflow_status",
        ),
        Index("ix_products_workflow_featured", "workflow_status", "is_featured", "showcase_position"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    sku: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), index=True, nullable=False)
    slug: Mapped[str] = mapped_column(String(220), unique=True, index=True, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    specifications_json: Mapped[dict[str, Any]] = mapped_column(
        JSON, default=dict, nullable=False
    )
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    category_id: Mapped[int] = mapped_column(
        ForeignKey("categories.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_featured: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    workflow_status: Mapped[str] = mapped_column(
        String(32), default="PUBLISHED", index=True, nullable=False
    )
    showcase_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    has_variants: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Sem estoque, o cliente pode pagar e a loja busca com o fornecedor. O prazo e o texto que ele le
    on_request: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    on_request_days: Mapped[str | None] = mapped_column(String(60), nullable=True)
    active_version_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "product_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_products_active_version_id",
        ),
        index=True,
        nullable=True,
    )
    draft_version_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "product_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_products_draft_version_id",
        ),
        index=True,
        nullable=True,
    )
    embedding_json: Mapped[list[float] | None] = mapped_column(JSON, nullable=True)

    @property
    def available_on_request(self) -> bool:
        """Com estoque, o produto vende normal, mesmo com a encomenda ligada."""
        return self.on_request and (self.inventory is None or self.inventory.sellable_quantity <= 0)

    category: Mapped["Category"] = relationship(back_populates="products")
    inventory: Mapped["Inventory | None"] = relationship(
        back_populates="product", uselist=False, cascade="all, delete-orphan"
    )
    variants: Mapped[list["ProductVariant"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    attributes: Mapped[list["ProductAttribute"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    images: Mapped[list["ProductImage"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    prices: Mapped[list["ProductPrice"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    versions: Mapped[list["ProductVersion"]] = relationship(
        back_populates="product",
        foreign_keys="[ProductVersion.product_id]",
        cascade="all, delete-orphan",
    )
    approvals: Mapped[list["ApprovalRequest"]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )
    cart_items: Mapped[list["CartItem"]] = relationship(back_populates="product")
    order_items: Mapped[list["OrderItem"]] = relationship(back_populates="product")
    reservations: Mapped[list["Reservation"]] = relationship(back_populates="product")
    exchange_requests: Mapped[list["ExchangeRequest"]] = relationship(back_populates="product")


class Inventory(TimestampMixin, Base):
    """Estoque do produto. E daqui que sai todo saldo mostrado na loja e pela IA."""

    __tablename__ = "inventory"
    __table_args__ = (
        CheckConstraint("quantity_available >= 0", name="ck_inventory_available_non_negative"),
        CheckConstraint("quantity_reserved >= 0", name="ck_inventory_reserved_non_negative"),
        CheckConstraint(
            "quantity_reserved <= quantity_available",
            name="ck_inventory_reserved_lte_available",
        ),
        CheckConstraint("min_stock_level >= 0", name="ck_inventory_min_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), unique=True, index=True, nullable=False
    )
    quantity_available: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quantity_reserved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    min_stock_level: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    warehouse_location: Mapped[str] = mapped_column(String(100), default="Matriz-Principal", nullable=False)

    product: Mapped["Product"] = relationship(back_populates="inventory")

    @property
    def sellable_quantity(self) -> int:
        """O que sobra depois de tirar as reservas."""
        return max(0, self.quantity_available - self.quantity_reserved)

    @property
    def is_in_stock(self) -> bool:
        return self.sellable_quantity > 0
