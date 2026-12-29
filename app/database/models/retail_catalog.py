"""Modelos ORM do ALPHATRIX Retail Edition: variantes, atributos, imagens, precos, versoes e aprovacoes."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedString

if TYPE_CHECKING:
    from app.database.models.catalog import Product


class ProductVariant(TimestampMixin, Base):
    """Variante fisica de um produto (ex.: tamanho, cor, voltagem, modelo)."""

    __tablename__ = "product_variants"
    __table_args__ = (
        CheckConstraint("stock_available >= 0", name="ck_variants_stock_available_non_neg"),
        CheckConstraint("stock_reserved >= 0", name="ck_variants_stock_reserved_non_neg"),
        CheckConstraint("stock_reserved <= stock_available", name="ck_variants_reserved_lte_avail"),
        CheckConstraint("price_override IS NULL OR price_override >= 0", name="ck_variants_price_non_neg"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sku: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    barcode: Mapped[str | None] = mapped_column(String(64), nullable=True)
    price_override: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    stock_available: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stock_reserved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    product: Mapped["Product"] = relationship(back_populates="variants")
    attributes: Mapped[list["ProductAttribute"]] = relationship(
        back_populates="variant", cascade="all, delete-orphan"
    )


class ProductAttribute(TimestampMixin, Base):
    """Atributo dinamico chave-valor para diferentes segmentos de varejo."""

    __tablename__ = "product_attributes"
    __table_args__ = (
        Index("ix_product_attr_key_val", "attribute_key", "attribute_value"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_variants.id", ondelete="CASCADE"), index=True, nullable=True
    )
    attribute_key: Mapped[str] = mapped_column(String(64), nullable=False)
    attribute_value: Mapped[str] = mapped_column(String(160), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)

    product: Mapped["Product"] = relationship(back_populates="attributes")
    variant: Mapped["ProductVariant | None"] = relationship(back_populates="attributes")


class ProductImage(TimestampMixin, Base):
    """Registro de imagem original, processada por IA ou previa em Object Storage."""

    __tablename__ = "product_images"
    __table_args__ = (
        CheckConstraint(
            "role IN ('original', 'ai_generated', 'preview', 'gallery', 'banner')",
            name="ck_product_images_valid_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_variants.id", ondelete="SET NULL"), index=True, nullable=True
    )
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "product_versions.id",
            ondelete="SET NULL",
            name="fk_product_images_version_id",
        ),
        index=True,
        nullable=True,
    )
    role: Mapped[str] = mapped_column(String(24), default="original", index=True, nullable=False)
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False)
    public_url: Mapped[str] = mapped_column(String(500), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(64), default="image/png", nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    product: Mapped["Product"] = relationship(back_populates="images")


class ProductPrice(TimestampMixin, Base):
    """Historico de precos. So um deles vale por vez."""

    __tablename__ = "product_prices"
    __table_args__ = (
        CheckConstraint("regular_price >= 0", name="ck_product_prices_reg_non_neg"),
        CheckConstraint(
            "promotional_price IS NULL OR promotional_price >= 0",
            name="ck_product_prices_promo_non_neg",
        ),
        Index(
            "uq_product_prices_current_simple",
            "product_id",
            unique=True,
            sqlite_where=text("is_current = 1 AND variant_id IS NULL"),
            postgresql_where=text("is_current IS TRUE AND variant_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_variants.id", ondelete="CASCADE"), index=True, nullable=True
    )
    currency: Mapped[str] = mapped_column(String(8), default="BRL", nullable=False)
    regular_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    promotional_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    product: Mapped["Product"] = relationship(back_populates="prices")


class ProductVersion(TimestampMixin, Base):
    """Snapshot versionado do produto para fluxo DRAFT -> PENDING_APPROVAL -> PUBLISHED."""

    __tablename__ = "product_versions"
    __table_args__ = (
        UniqueConstraint("product_id", "version_number", name="uq_product_version_number"),
        CheckConstraint(
            "state IN ('DRAFT', 'PROCESSING', 'PENDING_APPROVAL', 'APPROVED', 'PUBLISHED', 'REJECTED', 'FAILED', 'CANCELLED')",
            name="ck_product_versions_valid_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), default="DRAFT", index=True, nullable=False)
    snapshot_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    source_channel: Mapped[str] = mapped_column(String(32), default="web_admin", nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    product: Mapped["Product"] = relationship(
        back_populates="versions",
        foreign_keys=[product_id],
    )
    approvals: Mapped[list["ApprovalRequest"]] = relationship(
        back_populates="version", cascade="all, delete-orphan"
    )


class ApprovalRequest(TimestampMixin, Base):
    """Solicitacao de aprovacao vinculada a versao especifica e confirmada via WhatsApp."""

    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(
            "state IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED', 'EXPIRED', 'CANCELLED', 'SUPERSEDED')",
            name="ck_approval_requests_valid_state",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True, nullable=False
    )
    version_id: Mapped[int] = mapped_column(
        ForeignKey("product_versions.id", ondelete="CASCADE"), index=True, nullable=False
    )
    requested_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approver_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    approver_phone_e164: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    action_type: Mapped[str] = mapped_column(String(32), default="publish", nullable=False)
    approval_code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    code_hint: Mapped[str] = mapped_column(String(24), index=True, nullable=False)
    state: Mapped[str] = mapped_column(
        String(32), default="PENDING_APPROVAL", index=True, nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decision_notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    product: Mapped["Product"] = relationship(back_populates="approvals")
    version: Mapped["ProductVersion"] = relationship(back_populates="approvals")
