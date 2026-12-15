"""Modelos ORM de integracoes externas (Google Calendar, Wuzapi, destinatarios e webhooks)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin


class GoogleCalendarConnection(TimestampMixin, Base):
    """Conexao OAuth2 persistida com a conta Google Calendar configurada no painel."""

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
    phone_jid: Mapped[str | None] = mapped_column(String(120), nullable=True)
    last_qr_data_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class NotificationRecipient(TimestampMixin, Base):
    """Destinatarios WhatsApp configurados no painel /admin por tipo de evento/agente."""

    __tablename__ = "notification_recipients"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff')",
            name="ck_notification_recipients_event_type",
        ),
        UniqueConstraint("event_type", "whatsapp_phone", name="uq_recipient_event_phone"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    recipient_name: Mapped[str] = mapped_column(String(120), nullable=False)
    whatsapp_phone: Mapped[str] = mapped_column(String(32), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class NotificationDispatchLog(TimestampMixin, Base):
    """Historico auditavel de mensagens enviadas aos responsaveis via Wuzapi."""

    __tablename__ = "notification_dispatch_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    department: Mapped[str] = mapped_column(String(64), nullable=False)
    reference_code: Mapped[str | None] = mapped_column(String(80), index=True, nullable=True)
    recipient_name: Mapped[str] = mapped_column(String(120), nullable=False)
    recipient_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(String(48), default="wuzapi", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="logged_only", index=True, nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class WebhookProcessedEvent(TimestampMixin, Base):
    """Registro de idempotencia para eventos recebidos via webhook Wuzapi."""

    __tablename__ = "webhook_processed_events"
    __table_args__ = (
        UniqueConstraint("provider", "event_id", name="uq_webhook_provider_event"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    event_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
