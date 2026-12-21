"""mercadopago_sandbox

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16 09:45:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: Union[str, Sequence[str], None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create MercadoPagoConnection and PaymentTransaction tables for Sandbox/OAuth checkout."""
    op.create_table(
        "mercadopago_connections",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("connection_mode", sa.String(length=32), nullable=False),
        sa.Column("mp_user_id", sa.String(length=64), nullable=True),
        sa.Column("collector_email", sa.String(length=255), nullable=True),
        sa.Column("collector_nickname", sa.String(length=120), nullable=True),
        sa.Column("public_key", sa.String(length=255), nullable=True),
        sa.Column("access_token_enc", sa.Text(), nullable=False),
        sa.Column("refresh_token_enc", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sandbox_enabled", sa.Boolean(), nullable=False),
        sa.Column("checkout_enabled", sa.Boolean(), nullable=False),
        sa.Column("webhook_secret_enc", sa.Text(), nullable=True),
        sa.Column("connected_by_user_id", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "connection_mode IN ('oauth_sandbox', 'oauth_production', 'sandbox_token', 'local_sandbox')",
            name="ck_mp_connection_valid_mode",
        ),
        sa.ForeignKeyConstraint(["connected_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_mercadopago_connections_is_active", "mercadopago_connections", ["is_active"])
    op.create_index("ix_mercadopago_connections_mp_user_id", "mercadopago_connections", ["mp_user_id"])

    op.create_table(
        "payment_transactions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("environment", sa.String(length=24), nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("external_reference", sa.String(length=80), nullable=False),
        sa.Column("preference_id", sa.String(length=128), nullable=True),
        sa.Column("provider_payment_id", sa.String(length=128), nullable=True),
        sa.Column("payment_method", sa.String(length=48), nullable=False),
        sa.Column("amount", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("status_detail", sa.String(length=120), nullable=True),
        sa.Column("checkout_url", sa.String(length=600), nullable=True),
        sa.Column("payer_email", sa.String(length=255), nullable=True),
        sa.Column("raw_metadata_json", sa.JSON(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "environment IN ('sandbox', 'production')",
            name="ck_payment_tx_valid_env",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'cancelled', 'refunded', 'in_process')",
            name="ck_payment_tx_valid_status",
        ),
        sa.CheckConstraint("amount >= 0", name="ck_payment_tx_amount_non_negative"),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_payment_tx_provider_status", "payment_transactions", ["provider", "status"])
    op.create_index("ix_payment_transactions_order_id", "payment_transactions", ["order_id"])
    op.create_index(
        "ix_payment_transactions_external_reference",
        "payment_transactions",
        ["external_reference"],
        unique=True,
    )
    op.create_index("ix_payment_transactions_preference_id", "payment_transactions", ["preference_id"])
    op.create_index(
        "ix_payment_transactions_provider_payment_id",
        "payment_transactions",
        ["provider_payment_id"],
    )
    op.create_index("ix_payment_transactions_status", "payment_transactions", ["status"])
    op.create_index(
        "ix_payment_transactions_idempotency_key",
        "payment_transactions",
        ["idempotency_key"],
        unique=True,
    )


def downgrade() -> None:
    """Drop payment_transactions and mercadopago_connections."""
    op.drop_index("ix_payment_transactions_idempotency_key", table_name="payment_transactions")
    op.drop_index("ix_payment_transactions_status", table_name="payment_transactions")
    op.drop_index("ix_payment_transactions_provider_payment_id", table_name="payment_transactions")
    op.drop_index("ix_payment_transactions_preference_id", table_name="payment_transactions")
    op.drop_index("ix_payment_transactions_external_reference", table_name="payment_transactions")
    op.drop_index("ix_payment_transactions_order_id", table_name="payment_transactions")
    op.drop_index("ix_payment_tx_provider_status", table_name="payment_transactions")
    op.drop_table("payment_transactions")

    op.drop_index("ix_mercadopago_connections_mp_user_id", table_name="mercadopago_connections")
    op.drop_index("ix_mercadopago_connections_is_active", table_name="mercadopago_connections")
    op.drop_table("mercadopago_connections")
