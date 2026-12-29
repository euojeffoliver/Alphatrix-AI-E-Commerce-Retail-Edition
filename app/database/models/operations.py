"""Modelos ORM operacionais: entregas, trocas, recrutamento e campanhas."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedJSON, EncryptedString, EncryptedText

if TYPE_CHECKING:
    from app.database.models.catalog import Product
    from app.database.models.commerce import Order
    from app.database.models.users import Customer


class Delivery(TimestampMixin, Base):
    """Entrega ou recebimento na agenda, em janelas de 2 horas que nao se encostam."""

    __tablename__ = "deliveries"
    __table_args__ = (
        CheckConstraint("scheduled_end > scheduled_start", name="ck_deliveries_end_after_start"),
        CheckConstraint(
            "status IN ('scheduled', 'rescheduled', 'in_transit', 'delivered', 'cancelled')",
            name="ck_deliveries_valid_status",
        ),
        Index("ix_deliveries_status_window", "status", "scheduled_start", "scheduled_end"),
        Index("uq_deliveries_idempotency_key", "idempotency_key", unique=True),
        Index(
            "uq_deliveries_active_slot_start",
            "scheduled_start",
            unique=True,
            sqlite_where=text("status IN ('scheduled', 'rescheduled', 'in_transit')"),
            postgresql_where=text("status IN ('scheduled', 'rescheduled', 'in_transit')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), index=True, nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    scheduled_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    scheduled_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), default="scheduled", index=True, nullable=False)
    # "block" = horario fechado pela loja, sem fornecedor
    kind: Mapped[str] = mapped_column(
        String(16), default="delivery", server_default="delivery", nullable=False
    )
    address: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    supplier_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    google_event_id: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    google_event_link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    google_sync_status: Mapped[str] = mapped_column(
        String(32), default="not_connected", nullable=False
    )

    order: Mapped["Order | None"] = relationship(back_populates="deliveries")
    customer: Mapped["Customer | None"] = relationship(back_populates="deliveries")


class ExchangeRequest(TimestampMixin, Base):
    """Pedido de troca, sempre decidido por uma pessoa."""

    __tablename__ = "exchange_requests"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'in_review', 'approved', 'rejected', 'completed', 'cancelled')",
            name="ck_exchange_requests_valid_status",
        ),
        Index("uq_exchange_requests_idempotency_key", "idempotency_key", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    protocol: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    order_id: Mapped[int | None] = mapped_column(
        ForeignKey("orders.id", ondelete="SET NULL"), index=True, nullable=True
    )
    product_id: Mapped[int | None] = mapped_column(
        ForeignKey("products.id", ondelete="SET NULL"), index=True, nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    product_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reason: Mapped[str] = mapped_column(String(120), nullable=False)
    defect_description: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="open", index=True, nullable=False)
    requires_human_review: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    order: Mapped["Order | None"] = relationship(back_populates="exchange_requests")
    product: Mapped["Product | None"] = relationship(back_populates="exchange_requests")
    customer: Mapped["Customer | None"] = relationship(back_populates="exchange_requests")


class Candidate(TimestampMixin, Base):
    """Registro de candidato no banco de talentos (sem coleta de idade nem perfil comportamental)."""

    __tablename__ = "candidates"
    __table_args__ = (
        CheckConstraint(
            "status IN ('forwarded_to_hr', 'talent_bank', 'interviewing', 'hired', 'rejected')",
            name="ck_candidates_valid_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    phone: Mapped[str | None] = mapped_column(EncryptedString, nullable=True)
    position_applied: Mapped[str] = mapped_column(String(120), nullable=False)
    experience_summary: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    interview_answers_json: Mapped[dict[str, Any]] = mapped_column(
        EncryptedJSON, default=dict, nullable=False
    )
    evaluation_summary: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    status: Mapped[str] = mapped_column(
        String(32), default="forwarded_to_hr", index=True, nullable=False
    )


class Campaign(TimestampMixin, Base):
    """Campanha sazonal ou de relacionamento preparada e registrada para disparo futuro."""

    __tablename__ = "campaigns"
    __table_args__ = (
        CheckConstraint(
            "status IN ('prepared', 'scheduled', 'sent', 'cancelled')",
            name="ck_campaigns_valid_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    season_or_event: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    target_segment: Mapped[str] = mapped_column(String(120), default="all_customers", nullable=False)
    message_template: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="prepared", index=True, nullable=False)
    scheduled_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
