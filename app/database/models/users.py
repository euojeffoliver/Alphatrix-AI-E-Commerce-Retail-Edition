"""Modelos ORM de usuarios e perfil de clientes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.database.models.ai_ecosystem import Conversation, Document, HumanHandoff
    from app.database.models.commerce import Cart, Order, Reservation
    from app.database.models.operations import Delivery, ExchangeRequest


class User(TimestampMixin, Base):
    """Authenticated system user (customer, staff, company_admin/admin, or super_admin)."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('customer', 'staff', 'admin', 'company_admin', 'super_admin')",
            name="ck_users_valid_role",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    role: Mapped[str] = mapped_column(String(32), default="customer", nullable=False, index=True)
    permissions_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    totp_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    totp_verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    totp_last_step: Mapped[int | None] = mapped_column(Integer, nullable=True)
    totp_recovery_hashes_json: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)

    customer: Mapped["Customer | None"] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan"
    )
    channel_bindings: Mapped[list["UserChannelBinding"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    carts: Mapped[list["Cart"]] = relationship(back_populates="user")
    orders: Mapped[list["Order"]] = relationship(back_populates="user")
    reservations: Mapped[list["Reservation"]] = relationship(back_populates="user")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="user")
    uploaded_documents: Mapped[list["Document"]] = relationship(back_populates="uploaded_by_user")


class Customer(TimestampMixin, Base):
    """Commercial customer profile linked optionally to an authenticated User."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), index=True, nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    preferences_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)

    user: Mapped["User | None"] = relationship(back_populates="customer")
    orders: Mapped[list["Order"]] = relationship(back_populates="customer")
    reservations: Mapped[list["Reservation"]] = relationship(back_populates="customer")
    deliveries: Mapped[list["Delivery"]] = relationship(back_populates="customer")
    exchange_requests: Mapped[list["ExchangeRequest"]] = relationship(back_populates="customer")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="customer")
    human_handoffs: Mapped[list["HumanHandoff"]] = relationship(back_populates="customer")


class RevokedToken(Base):
    """Persistência de tokens revogados no logout (`jti`), sobrevivendo a reinícios e multi-worker."""

    __tablename__ = "revoked_tokens"

    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    expires_at: Mapped[int] = mapped_column(Integer, index=True, nullable=False)


class UserChannelBinding(TimestampMixin, Base):
    """Vínculo verificado entre usuário e canal externo (ex.: WhatsApp do gestor)."""

    __tablename__ = "user_channel_bindings"
    __table_args__ = (
        UniqueConstraint("channel", "external_id_e164", name="uq_user_channel_external"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False
    )
    channel: Mapped[str] = mapped_column(String(32), default="whatsapp", nullable=False)
    external_id_e164: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    can_manage_catalog: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_approve_publish: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    user: Mapped["User"] = relationship(back_populates="channel_bindings")
