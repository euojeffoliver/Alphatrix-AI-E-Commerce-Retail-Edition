"""pending_order_notices

Avisos de pagamento gravados junto com o pagamento, para sairem mesmo se o servidor cair.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-25 22:30:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0021"
down_revision: Union[str, Sequence[str], None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pending_order_notices",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("order_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("payment_id", sa.String(length=128), nullable=True),
        sa.Column("reason", sa.String(length=200), nullable=True),
        sa.Column("refund_id", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_try_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('paid_staff', 'paid_courier', 'paid_customer', 'payment_review', 'new_order_staff',"
            " 'ready', 'shipped', 'delivered', 'cancelled', 'refunded', 'refund_owner')",
            name="ck_pending_order_notices_valid_kind",
        ),
        sa.ForeignKeyConstraint(["order_id"], ["orders.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["refund_id"], ["payment_refunds.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_pending_order_notices_order_id", "pending_order_notices", ["order_id"])
    op.create_index("ix_pending_order_notices_next_try_at", "pending_order_notices", ["next_try_at"])


def downgrade() -> None:
    op.drop_index("ix_pending_order_notices_next_try_at", table_name="pending_order_notices")
    op.drop_index("ix_pending_order_notices_order_id", table_name="pending_order_notices")
    op.drop_table("pending_order_notices")
