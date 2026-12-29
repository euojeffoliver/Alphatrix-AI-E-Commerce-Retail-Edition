"""Modelos ORM de usuarios e perfil de clientes."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedString

if TYPE_CHECKING:
    from app.database.models.ai_ecosystem import Conversation, Document, HumanHandoff
    from app.database.models.commerce import Cart, Order, Reservation
    from app.database.models.operations import Delivery, ExchangeRequest


class User(TimestampMixin, Base):
    """Quem entra no sistema: cliente, funcionario ou administrador."""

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

    # WhatsApp que recebe os codigos de acesso; separado do telefone de contato dos pedidos, que a
    # pessoa troca no checkout sem 2FA
    phone: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Preenchido pelo ADM ao redefinir: a senha antiga ja nao vale e so um codigo libera a nova
    access_reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    customer: Mapped["Customer | None"] = relationship(
        back_populates="user", uselist=False, cascade="all, delete-orphan"
    )
    channel_bindings: Mapped[list["UserChannelBinding"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    carts: Mapped[list["Cart"]] = relationship(back_populates="user")
    # O banco impede apagar quem tem pedido; sem isto o pedido ficaria sem dono
    orders: Mapped[list["Order"]] = relationship(back_populates="user", passive_deletes="all")
    reservations: Mapped[list["Reservation"]] = relationship(back_populates="user")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="user")
    uploaded_documents: Mapped[list["Document"]] = relationship(back_populates="uploaded_by_user")


class Customer(TimestampMixin, Base):
    """Dados de contato do cliente. A conta e opcional: quem fala so pelo WhatsApp nao tem."""

    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), unique=True, nullable=True
    )
    name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    phone: Mapped[str | None] = mapped_column(EncryptedString, index=True, nullable=True)
    address: Mapped[str | None] = mapped_column(Text, nullable=True)
    city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    postal_code: Mapped[str | None] = mapped_column(String(20), nullable=True)
    preferences_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Lembretes de carrinho so para quem marcou que aceita (LGPD); a data e a prova do aceite
    marketing_opt_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User | None"] = relationship(back_populates="customer")
    orders: Mapped[list["Order"]] = relationship(back_populates="customer")
    reservations: Mapped[list["Reservation"]] = relationship(back_populates="customer")
    deliveries: Mapped[list["Delivery"]] = relationship(back_populates="customer")
    exchange_requests: Mapped[list["ExchangeRequest"]] = relationship(back_populates="customer")
    conversations: Mapped[list["Conversation"]] = relationship(back_populates="customer")
    human_handoffs: Mapped[list["HumanHandoff"]] = relationship(back_populates="customer")


class AccountCode(TimestampMixin, Base):
    """Codigo de 6 numeros para confirmar telefone ou recuperar o acesso; guarda so o HMAC dele."""

    __tablename__ = "account_codes"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('verify_phone', 'forgot_password', 'access_reset')",
            name="ck_account_codes_valid_purpose",
        ),
        # Um codigo por pessoa e finalidade: pedir outro substitui o anterior
        UniqueConstraint("user_id", "purpose", name="uq_account_codes_user_purpose"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(24), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    destination: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Envios dentro da janela atual, para limitar o "enviar de novo"
    sends: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StaffAccessCode(TimestampMixin, Base):
    """Codigo que abre o link do pedido para quem recebe os avisos de vendas; guarda so o HMAC dele."""

    __tablename__ = "staff_access_codes"
    __table_args__ = (UniqueConstraint("recipient_id", name="uq_staff_access_codes_recipient"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    recipient_id: Mapped[int] = mapped_column(
        ForeignKey("notification_recipients.id", ondelete="CASCADE"), nullable=False
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    destination: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sends: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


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
    external_id_e164: Mapped[str] = mapped_column(EncryptedString, index=True, nullable=False)
    can_manage_catalog: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_approve_publish: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    user: Mapped["User"] = relationship(back_populates="channel_bindings")
