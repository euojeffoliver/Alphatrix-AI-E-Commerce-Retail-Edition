"""coupon_per_customer

Limite de usos do cupom por cliente. Os cupons que ja existem passam a valer uma vez por cliente.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-24 15:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0014"
down_revision: Union[str, Sequence[str], None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("coupons") as batch:
        batch.add_column(
            sa.Column("max_uses_per_customer", sa.Integer(), server_default="1", nullable=True)
        )
        batch.create_check_constraint(
            "ck_coupons_per_customer_positive", "max_uses_per_customer >= 1"
        )


def downgrade() -> None:
    with op.batch_alter_table("coupons") as batch:
        batch.drop_constraint("ck_coupons_per_customer_positive", type_="check")
        batch.drop_column("max_uses_per_customer")
