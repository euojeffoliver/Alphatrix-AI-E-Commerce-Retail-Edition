"""store_features

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-23 18:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0011"
down_revision: Union[str, Sequence[str], None] = "0010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamps() -> tuple[sa.Column, sa.Column]:
    return (
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


_NEW_COLUMNS: dict[str, tuple[tuple[str, sa.types.TypeEngine], ...]] = {
    "orders": (
        ("recipient_name", sa.String(160)),
        ("recipient_phone", sa.String(32)),
        ("coupon_code", sa.String(32)),
        ("ready_for_pickup_at", sa.DateTime(timezone=True)),
        ("delivered_at", sa.DateTime(timezone=True)),
        ("payment_reminder_at", sa.DateTime(timezone=True)),
    ),
    "carts": (("reminded_at", sa.DateTime(timezone=True)),),
    "customers": (("marketing_opt_in_at", sa.DateTime(timezone=True)),),
}


def upgrade() -> None:
    """Cria as tabelas novas e so acrescenta colunas opcionais ou com valor padrao."""
    for table, columns in _NEW_COLUMNS.items():
        for name, column_type in columns:
            op.add_column(table, sa.Column(name, column_type, nullable=True))
    op.add_column(
        "orders",
        sa.Column("discount_amount", sa.Numeric(10, 2), nullable=False, server_default="0"),
    )
    op.create_index("ix_orders_coupon_code", "orders", ["coupon_code"])
    op.add_column(
        "deliveries",
        sa.Column("kind", sa.String(16), nullable=False, server_default="delivery"),
    )

    op.create_table(
        "app_settings",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value_json", sa.JSON(), nullable=False),
        sa.Column("secret_enc", sa.Text(), nullable=True),
        sa.Column(
            "updated_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        *_timestamps(),
    )
    op.create_table(
        "payment_refunds",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="RESTRICT"), nullable=False
        ),
        sa.Column("provider_payment_id", sa.String(128), nullable=False),
        sa.Column("provider_refund_id", sa.String(128), nullable=True),
        sa.Column("idempotency_key", sa.String(64), nullable=False, unique=True),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("reason", sa.String(300), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_detail", sa.String(300), nullable=True),
        sa.Column(
            "requested_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        *_timestamps(),
        sa.CheckConstraint("amount > 0", name="ck_payment_refunds_amount_positive"),
        sa.CheckConstraint(
            "status IN ('processing', 'approved', 'failed')", name="ck_payment_refunds_valid_status"
        ),
    )
    op.create_index("ix_payment_refunds_order_id", "payment_refunds", ["order_id"])
    op.create_index(
        "uq_payment_refunds_processing_order",
        "payment_refunds",
        ["order_id"],
        unique=True,
        sqlite_where=sa.text("status = 'processing'"),
        postgresql_where=sa.text("status = 'processing'"),
    )
    op.create_table(
        "ai_usage_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("agent", sa.String(48), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("estimated_cost_brl", sa.Numeric(12, 6), nullable=True),
        sa.Column("error_type", sa.String(80), nullable=True),
        sa.Column("conversation_hash", sa.String(24), nullable=True),
    )
    op.create_index("ix_ai_usage_events_created_at", "ai_usage_events", ["created_at"])
    op.create_table(
        "web_search_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("query", sa.String(300), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("source_count", sa.Integer(), nullable=False),
    )
    op.create_index("ix_web_search_logs_created_at", "web_search_logs", ["created_at"])
    op.create_table(
        "coupons",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("value", sa.Numeric(10, 2), nullable=False),
        sa.Column("min_subtotal", sa.Numeric(10, 2), nullable=False),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("kind IN ('percent', 'fixed')", name="ck_coupons_valid_kind"),
        sa.CheckConstraint("value > 0", name="ck_coupons_value_positive"),
    )
    op.create_table(
        "shipping_zones",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("cep_start", sa.Integer(), nullable=False),
        sa.Column("cep_end", sa.Integer(), nullable=False),
        sa.Column("fee", sa.Numeric(10, 2), nullable=False),
        sa.Column("free_above", sa.Numeric(10, 2), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("cep_end >= cep_start", name="ck_shipping_zones_valid_range"),
        sa.CheckConstraint("fee >= 0", name="ck_shipping_zones_fee_non_negative"),
    )
    op.create_table(
        "product_reviews",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("rating", sa.Integer(), nullable=False),
        sa.Column("comment", sa.String(600), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("user_id", "product_id", name="uq_product_reviews_user_product"),
        sa.CheckConstraint("rating BETWEEN 1 AND 5", name="ck_product_reviews_rating"),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name="ck_product_reviews_valid_status"
        ),
    )
    op.create_index(
        "ix_product_reviews_product_status", "product_reviews", ["product_id", "status"]
    )


def downgrade() -> None:
    """Remove as tabelas e colunas; o historico de estornos e de uso da IA se perde."""
    for table in (
        "product_reviews",
        "shipping_zones",
        "coupons",
        "web_search_logs",
        "ai_usage_events",
        "payment_refunds",
        "app_settings",
    ):
        op.drop_table(table)
    op.drop_column("deliveries", "kind")
    op.drop_index("ix_orders_coupon_code", table_name="orders")
    op.drop_column("orders", "discount_amount")
    for table, columns in _NEW_COLUMNS.items():
        for name, _column_type in columns:
            op.drop_column(table, name)
