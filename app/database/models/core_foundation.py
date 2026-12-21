"""Modelos ORM de fundacao comercial: trilha de auditoria imutavel e configuracoes da loja."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, TimestampMixin, utc_now


class AuditLog(Base):
    """Registro append-only de operacoes administrativas, RBAC, aprovacao e configuracao."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_entity", "entity_type", "entity_id"),
        Index("ix_audit_logs_actor_created", "actor_user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    actor_channel: Mapped[str] = mapped_column(String(32), default="web_admin", nullable=False)
    actor_identifier: Mapped[str | None] = mapped_column(String(120), nullable=True)
    action: Mapped[str] = mapped_column(String(80), index=True, nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, index=True, nullable=False
    )


class StoreSettings(TimestampMixin, Base):
    """Configuracao institucional, expediente e identidade visual parametrizada por cliente."""

    __tablename__ = "store_settings"
    __table_args__ = (
        CheckConstraint(
            "showcase_limit >= 1 AND showcase_limit <= 100",
            name="ck_store_settings_showcase_limit",
        ),
        CheckConstraint(
            "reservation_ttl_minutes >= 1 AND reservation_ttl_minutes <= 1440",
            name="ck_store_settings_reservation_ttl",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    store_key: Mapped[str] = mapped_column(
        String(32), default="default", unique=True, index=True, nullable=False
    )
    store_name: Mapped[str] = mapped_column(String(120), default="ALPHATRIX", nullable=False)
    legal_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    tagline: Mapped[str] = mapped_column(String(200), default="Design & Performance", nullable=False)
    address: Mapped[str] = mapped_column(Text, default="", nullable=False)
    support_channels: Mapped[str] = mapped_column(
        Text,
        default="Atendimento digital 24/7 via assistente inteligente e equipe humana em horário comercial.",
        nullable=False,
    )
    timezone: Mapped[str] = mapped_column(String(64), default="America/Sao_Paulo", nullable=False)
    business_hours_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    showcase_limit: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    reservation_ttl_minutes: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    active_theme_slug: Mapped[str] = mapped_column(
        String(64), default="studio-concreto", nullable=False
    )
    theme_tokens_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class AIJob(TimestampMixin, Base):
    """Fila persistente e rastreavel de jobs assincronos de IA (Nano Banana e Pipeline)."""

    __tablename__ = "ai_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('QUEUED', 'PROCESSING', 'PENDING_APPROVAL', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name="ck_ai_jobs_status",
        ),
        Index("ix_ai_jobs_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="QUEUED", index=True, nullable=False)
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"), index=True, nullable=True
    )
    version_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_versions.id", ondelete="SET NULL"), nullable=True
    )
    requested_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    result_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
