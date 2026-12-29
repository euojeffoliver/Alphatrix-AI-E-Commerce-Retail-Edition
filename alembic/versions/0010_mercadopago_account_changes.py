"""mercadopago_account_changes

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-23 12:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: Union[str, Sequence[str], None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Cria o state OAuth no servidor e a carencia de troca de conta. Nao altera tabelas existentes."""
    op.create_table(
        "mercadopago_oauth_states",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("session_jti", sa.String(64), nullable=False),
        sa.Column("code_verifier_enc", sa.Text(), nullable=False),
        sa.Column("redirect_uri", sa.String(600), nullable=False),
        sa.Column("return_to", sa.String(64), nullable=False),
        sa.Column("sandbox", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_mercadopago_oauth_states_expires_at", "mercadopago_oauth_states", ["expires_at"]
    )
    op.create_table(
        "mercadopago_account_changes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("previous_mp_user_id", sa.String(64), nullable=True),
        sa.Column("previous_label", sa.String(255), nullable=True),
        sa.Column(
            "new_connection_id",
            sa.Integer(),
            sa.ForeignKey("mercadopago_connections.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "requested_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("requester_auth_version", sa.String(32), nullable=False),
        sa.Column("requested_ip", sa.String(64), nullable=True),
        sa.Column("effective_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("owner_alert_attempted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("owner_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolution", sa.String(120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'applied', 'cancelled', 'superseded')",
            name="ck_mp_account_change_valid_status",
        ),
    )
    op.create_index(
        "ix_mercadopago_account_changes_new_connection_id",
        "mercadopago_account_changes",
        ["new_connection_id"],
    )
    op.create_index(
        "uq_mp_account_change_pending",
        "mercadopago_account_changes",
        ["status"],
        unique=True,
        sqlite_where=sa.text("status = 'pending'"),
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    """Remove as tabelas; conexoes de trocas pendentes ficam inativas e nao recebem pagamentos."""
    op.drop_table("mercadopago_account_changes")
    op.drop_table("mercadopago_oauth_states")
