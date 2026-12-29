"""pickup_deadline_coupon_phone

Prazo de retirada de cada pedido e o WhatsApp confirmado de quem usou o cupom.
Pedidos antigos ficam sem prazo: ninguem avisou o cliente, entao o sistema nao os cancela sozinho.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-24 20:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0015"
down_revision: Union[str, Sequence[str], None] = "0014"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("pickup_deadline", sa.Date(), nullable=True))
        batch.add_column(sa.Column("coupon_phone", sa.String(length=255), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("coupon_phone")
        batch.drop_column("pickup_deadline")
