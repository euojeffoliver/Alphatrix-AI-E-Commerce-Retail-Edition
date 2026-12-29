"""order_couriers

Entregador que a loja escolheu para cada pedido.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-26 21:30:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0025"
down_revision: Union[str, Sequence[str], None] = "0024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "order_couriers",
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("recipient_id", sa.Integer(), nullable=True),
        sa.Column("courier_name", sa.String(length=120), nullable=True),
        sa.Column("declined_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["recipient_id"], ["notification_recipients.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("order_id"),
    )
    op.create_index("ix_order_couriers_recipient_id", "order_couriers", ["recipient_id"])
    # O entregador deixou de ser avisado na venda: agora e quando o pedido entra em preparacao
    op.execute("DELETE FROM pending_order_notices WHERE kind = 'paid_courier'")


def downgrade() -> None:
    op.drop_index("ix_order_couriers_recipient_id", table_name="order_couriers")
    op.drop_table("order_couriers")
