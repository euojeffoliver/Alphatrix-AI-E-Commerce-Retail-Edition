"""Modelos ORM de integracoes externas (Google Calendar, Mercado Pago, Wuzapi, destinatarios e webhooks)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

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
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedJSON, EncryptedString, EncryptedText


class GoogleCalendarConnection(TimestampMixin, Base):
    """Conta do Google Agenda ligada a loja."""

    __tablename__ = "google_calendar_connections"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    connected_email: Mapped[str] = mapped_column(String(255), nullable=False)
    calendar_id: Mapped[str] = mapped_column(String(255), default="primary", nullable=False)
    access_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    scopes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class WuzapiConfig(TimestampMixin, Base):
    """Configuracao da instancia Wuzapi para envio e recepcao WhatsApp."""

    __tablename__ = "wuzapi_configs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    user_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    logged_in: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    phone_jid: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    last_qr_data_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class NotificationRecipient(TimestampMixin, Base):
    """Destinatarios WhatsApp configurados no painel /admin por tipo de evento/agente."""

    __tablename__ = "notification_recipients"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff', 'courier')",
            name="ck_notification_recipients_event_type",
        ),
        UniqueConstraint("event_type", "whatsapp_phone", name="uq_recipient_event_phone"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    recipient_name: Mapped[str] = mapped_column(String(120), nullable=False)
    whatsapp_phone: Mapped[str] = mapped_column(EncryptedString, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class NotificationDispatchLog(TimestampMixin, Base):
    """Historico auditavel de mensagens enviadas aos responsaveis via Wuzapi."""

    __tablename__ = "notification_dispatch_logs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('sent', 'failed', 'logged_only', 'pending_retry')",
            name="ck_dispatch_logs_valid_status",
        ),
        Index("ix_dispatch_logs_event_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    reference_code: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    recipient_name: Mapped[str] = mapped_column(String(120), nullable=False)
    # Telefone ou, na API oficial, o ID de quem esconde o telefone
    recipient_phone: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    message: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    provider: Mapped[str] = mapped_column(String(48), default="wuzapi", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="logged_only", index=True, nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)


class WebhookProcessedEvent(TimestampMixin, Base):
    """Avisos de fora que ja foram tratados. O WhatsApp e o Mercado Pago repetem o mesmo aviso."""

    __tablename__ = "webhook_processed_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_webhook_provider_event"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class PendingInboundMessage(TimestampMixin, Base):
    """Mensagem de cliente que ainda nao foi respondida. E apagada quando a resposta sai."""

    __tablename__ = "pending_inbound_messages"
    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_pending_inbound_provider_event"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    data_json: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON, nullable=False)
    reply: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    # A conversa ja gravou alguma coisa: refazer poderia repetir uma reserva ou troca
    acted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_try_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class MercadoPagoConnection(TimestampMixin, Base):
    """Conexao Mercado Pago (Producao Real, OAuth2 do lojista ou Sandbox) vinculada a instalacao."""

    __tablename__ = "mercadopago_connections"
    __table_args__ = (
        CheckConstraint(
            "connection_mode IN ('oauth_sandbox', 'oauth_production', 'sandbox_token', 'production_token', 'local_sandbox')",
            name="ck_mp_connection_valid_mode",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    connection_mode: Mapped[str] = mapped_column(String(32), default="local_sandbox", nullable=False)
    mp_user_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    collector_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    collector_nickname: Mapped[str | None] = mapped_column(String(120), nullable=True)
    public_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    access_token_enc: Mapped[str] = mapped_column(Text, default="", nullable=False)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sandbox_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    checkout_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    connected_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class MercadoPagoOAuthState(Base):
    """Autorizacao OAuth em andamento: o navegador so conhece um valor aleatorio de uso unico."""

    __tablename__ = "mercadopago_oauth_states"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    session_jti: Mapped[str] = mapped_column(String(64), nullable=False)
    code_verifier_enc: Mapped[str] = mapped_column(Text, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(String(600), nullable=False)
    return_to: Mapped[str] = mapped_column(String(64), nullable=False)
    sandbox: Mapped[bool] = mapped_column(Boolean, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class MercadoPagoAccountChange(TimestampMixin, Base):
    """Troca da conta recebedora, que so vale depois da carencia e do alerta ao dono."""

    __tablename__ = "mercadopago_account_changes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'applied', 'cancelled', 'superseded')",
            name="ck_mp_account_change_valid_status",
        ),
        # No maximo uma troca em carencia por instalacao
        Index(
            "uq_mp_account_change_pending",
            "status",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    previous_mp_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    previous_label: Mapped[str | None] = mapped_column(String(255), nullable=True)
    new_connection_id: Mapped[int] = mapped_column(
        ForeignKey("mercadopago_connections.id", ondelete="CASCADE"), index=True, nullable=False
    )
    requested_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # Se a senha ou o 2FA de quem pediu mudar durante a carencia, a troca e descartada
    requester_auth_version: Mapped[str] = mapped_column(String(32), nullable=False)
    requested_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    owner_alert_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    owner_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(120), nullable=True)


class PaymentTransaction(TimestampMixin, Base):
    """Transacao de pagamento online (Mercado Pago Sandbox/Producao) vinculada a um pedido."""

    __tablename__ = "payment_transactions"
    __table_args__ = (
        CheckConstraint(
            "environment IN ('sandbox', 'production')",
            name="ck_payment_tx_valid_env",
        ),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'refunded', 'in_process')",
            name="ck_payment_tx_valid_status",
        ),
        CheckConstraint("amount >= 0", name="ck_payment_tx_amount_non_negative"),
        Index("ix_payment_tx_provider_status", "provider", "status"),
        # Um pagamento do Mercado Pago nunca paga dois pedidos
        Index("uq_payment_tx_provider_payment", "provider", "provider_payment_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), default="mercadopago", nullable=False)
    environment: Mapped[str] = mapped_column(String(24), default="sandbox", nullable=False)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True, nullable=False
    )
    external_reference: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    preference_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    payment_method: Mapped[str] = mapped_column(String(48), default="mercadopago_sandbox", nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="BRL", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    status_detail: Mapped[str | None] = mapped_column(String(120), nullable=True)
    checkout_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    payer_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    raw_metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
