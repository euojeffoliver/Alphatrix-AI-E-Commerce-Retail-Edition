"""Tabelas do atendimento: conversas, mensagens, pedidos de atendente e PDFs."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, TimestampMixin
from app.database.encrypted_types import EncryptedJSON, EncryptedString, EncryptedText

if TYPE_CHECKING:
    from app.database.models.users import Customer, User


class Conversation(TimestampMixin, Base):
    """Uma conversa, do site ou do WhatsApp."""

    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'escalated', 'closed', 'archived')",
            name="ck_conversations_valid_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    session_id: Mapped[str] = mapped_column(EncryptedString, unique=True, index=True, nullable=False)
    channel: Mapped[str] = mapped_column(
        String(40), default="web_whatsapp_sim", index=True, nullable=False
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="active", index=True, nullable=False)
    current_agent: Mapped[str | None] = mapped_column(String(64), nullable=True)
    context_json: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON, default=dict, nullable=False)

    user: Mapped["User | None"] = relationship(back_populates="conversations")
    customer: Mapped["Customer | None"] = relationship(back_populates="conversations")
    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", cascade="all, delete-orphan"
    )
    human_handoffs: Mapped[list["HumanHandoff"]] = relationship(back_populates="conversation")


class Message(TimestampMixin, Base):
    """Individual multimodal message exchanged within a Conversation."""

    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_conv_created", "conversation_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=False
    )
    sender: Mapped[str] = mapped_column(String(32), nullable=False)
    agent_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    modality: Mapped[str] = mapped_column(String(24), default="text", nullable=False)
    content: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    media_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(EncryptedJSON, default=dict, nullable=False)

    conversation: Mapped["Conversation"] = relationship(back_populates="messages")


class HumanHandoff(TimestampMixin, Base):
    """Pedido de atendente, com o resumo da conversa."""

    __tablename__ = "human_handoffs"
    __table_args__ = (
        CheckConstraint(
            "priority IN ('low', 'medium', 'high', 'urgent')",
            name="ck_human_handoffs_valid_priority",
        ),
        CheckConstraint(
            "status IN ('pending', 'in_progress', 'resolved')",
            name="ck_human_handoffs_valid_status",
        ),
        Index(
            "ix_human_handoffs_status_priority_created",
            "status",
            "priority",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="SET NULL"), index=True, nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        ForeignKey("customers.id", ondelete="SET NULL"), index=True, nullable=True
    )
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    priority: Mapped[str] = mapped_column(String(24), default="medium", index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    context_summary: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    # O que o colaborador le antes de assumir; sem telefone nem documento
    summary: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    assigned_to: Mapped[str | None] = mapped_column(String(120), nullable=True)
    recipient_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_recipients.id", ondelete="SET NULL", name="fk_human_handoffs_recipient_id"),
        index=True,
        nullable=True,
    )
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_notes: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)

    conversation: Mapped["Conversation | None"] = relationship(back_populates="human_handoffs")
    customer: Mapped["Customer | None"] = relationship(back_populates="human_handoffs")


class Document(TimestampMixin, Base):
    """PDF enviado pela loja. Os vetores dele ficam no FAISS."""

    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    category: Mapped[str] = mapped_column(String(64), default="general", index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="uploaded", index=True, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    uploaded_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True
    )
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    uploaded_by_user: Mapped["User | None"] = relationship(back_populates="uploaded_documents")
