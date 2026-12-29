"""Modelos ORM de estornos, uso da IA, pesquisa na internet, cupons, frete por CEP, avaliacoes, jeitos de atender e instrucoes."""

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


class AppSetting(TimestampMixin, Base):
    """Configuracao do painel em chave/valor. Segredos ficam so em `secret_enc`, sempre cifrados."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class PendingOrderNotice(TimestampMixin, Base):
    """Aviso de pedido que ainda precisa sair. Nasce com a mudanca do pedido e e apagado depois do envio."""

    __tablename__ = "pending_order_notices"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('paid_staff', 'paid_courier', 'paid_customer', 'payment_review', 'new_order_staff',"
            " 'ready', 'shipped', 'delivered', 'cancelled', 'refunded', 'refund_owner')",
            name="ck_pending_order_notices_valid_kind",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    refund_id: Mapped[int | None] = mapped_column(ForeignKey("payment_refunds.id", ondelete="CASCADE"), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_try_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)


class OrderCourier(TimestampMixin, Base):
    """Entregador do pedido, um so. O nome fica no historico se ele sair da lista da loja."""

    __tablename__ = "order_couriers"

    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), primary_key=True)
    recipient_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_recipients.id", ondelete="SET NULL"), index=True, nullable=True
    )
    courier_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # Quem disse que nao pode ir: vale so para este pedido
    declined_json: Mapped[list[int]] = mapped_column(JSON, default=list, nullable=False)


class PaymentRefund(TimestampMixin, Base):
    """Pedido de estorno ao Mercado Pago; nasce antes da chamada para nunca haver dinheiro sem rastro."""

    __tablename__ = "payment_refunds"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_payment_refunds_amount_positive"),
        CheckConstraint(
            "status IN ('processing', 'approved', 'failed')", name="ck_payment_refunds_valid_status"
        ),
        # So um estorno em andamento por pedido: clique duplo e duas abas nao pagam duas vezes
        Index(
            "uq_payment_refunds_processing_order",
            "order_id",
            unique=True,
            sqlite_where=text("status = 'processing'"),
            postgresql_where=text("status = 'processing'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(
        ForeignKey("orders.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    provider_payment_id: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_refund_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    reason: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="processing", nullable=False)
    error_detail: Mapped[str | None] = mapped_column(String(300), nullable=True)
    requested_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class AIUsageEvent(Base):
    """Uma chamada a IA: so numeros, nunca o texto da conversa."""

    __tablename__ = "ai_usage_events"
    __table_args__ = (Index("ix_ai_usage_events_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    agent: Mapped[str] = mapped_column(String(48), nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Nulo = modelo sem preco cadastrado; mostrar zero esconderia o gasto
    estimated_cost_brl: Mapped[Decimal | None] = mapped_column(Numeric(12, 6), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    conversation_hash: Mapped[str | None] = mapped_column(String(24), nullable=True)


class AITurnTrace(Base):
    """Passo a passo de uma mensagem atendida: so nomes de etapas e tempos, nunca o texto."""

    __tablename__ = "ai_turn_traces"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('answered', 'human', 'refused', 'error')", name="ck_ai_turn_traces_valid_outcome"
        ),
        Index("ix_ai_turn_traces_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    conversation_hash: Mapped[str] = mapped_column(String(24), nullable=False)
    channel: Mapped[str] = mapped_column(String(40), nullable=False)
    agent: Mapped[str] = mapped_column(String(48), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # Nulo: a resposta nao precisava de conferencia
    check_result: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(80), nullable=True)
    total_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    steps_json: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)


class WebSearchLog(Base):
    """Registro de cada pesquisa na internet. O resultado nao e guardado: os termos do Google limitam isso."""

    __tablename__ = "web_search_logs"
    __table_args__ = (Index("ix_web_search_logs_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    query: Mapped[str] = mapped_column(String(300), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    source_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class Coupon(TimestampMixin, Base):
    """Cupom de desconto; o uso e contado pelos pedidos, para um cancelamento devolver a vaga."""

    __tablename__ = "coupons"
    __table_args__ = (
        CheckConstraint("kind IN ('percent', 'fixed')", name="ck_coupons_valid_kind"),
        CheckConstraint("value > 0", name="ck_coupons_value_positive"),
        CheckConstraint("kind <> 'percent' OR value <= 100", name="ck_coupons_percent_up_to_100"),
        CheckConstraint("max_uses_per_customer >= 1", name="ck_coupons_per_customer_positive"),
        # Duas abas adicionando ao carrinho juntas nao criam dois cupons da mesma campanha
        Index("uq_coupons_campaign_user", "campaign_id", "user_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    min_subtotal: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"), nullable=False)
    max_uses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Vazio: o mesmo cliente usa quantas vezes quiser
    max_uses_per_customer: Mapped[int | None] = mapped_column(
        Integer, default=1, server_default="1", nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Preenchidos juntos no cupom pessoal de campanha. O desconto e o prazo que valem sao os da campanha
    campaign_id: Mapped[int | None] = mapped_column(
        ForeignKey("campaigns.id", ondelete="CASCADE", name="fk_coupons_campaign_id_campaigns"), nullable=True
    )
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE", name="fk_coupons_user_id_users"), index=True, nullable=True
    )


class ShippingZone(TimestampMixin, Base):
    """Frete por faixa de CEP."""

    __tablename__ = "shipping_zones"
    __table_args__ = (
        CheckConstraint("cep_end >= cep_start", name="ck_shipping_zones_valid_range"),
        CheckConstraint("fee >= 0", name="ck_shipping_zones_fee_non_negative"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    cep_start: Mapped[int] = mapped_column(Integer, nullable=False)
    cep_end: Mapped[int] = mapped_column(Integer, nullable=False)
    fee: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    free_above: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)


class ProductReview(TimestampMixin, Base):
    """Avaliacao de quem comprou e recebeu; so aparece na loja depois de aprovada."""

    __tablename__ = "product_reviews"
    __table_args__ = (
        UniqueConstraint("user_id", "product_id", name="uq_product_reviews_user_product"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_product_reviews_rating"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name="ck_product_reviews_valid_status"
        ),
        Index("ix_product_reviews_product_status", "product_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True, nullable=False)
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(String(600), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)


class ServiceSkill(TimestampMixin, Base):
    """Jeito de atender: ficha escrita pelo gerente que a IA abre quando o assunto aparece."""

    __tablename__ = "service_skills"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    when_to_use: Mapped[str] = mapped_column(String(300), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Texto de antes da ultima mudanca, para o botao de voltar
    previous_json: Mapped[dict[str, str] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    uses: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentInstruction(TimestampMixin, Base):
    """Versao do jeito de atender de um agente. Sem nenhuma em uso, vale o .md do projeto."""

    __tablename__ = "agent_instructions"
    __table_args__ = (
        CheckConstraint("source IN ('gestor', 'ia')", name="ck_agent_instructions_valid_source"),
        # O banco garante uma so em uso por agente, mesmo com dois administradores ao mesmo tempo
        Index(
            "uq_agent_instructions_active", "agent", unique=True,
            sqlite_where=text("is_active"), postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    agent: Mapped[str] = mapped_column(String(48), index=True, nullable=False)
    guidance: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
