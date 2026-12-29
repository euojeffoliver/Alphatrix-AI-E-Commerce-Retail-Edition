"""on_request

Venda sob encomenda: o produto sem estoque pode ser pago pelo site, e a loja busca com o fornecedor.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-28 15:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0028"
down_revision: Union[str, Sequence[str], None] = "0027"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _flag() -> sa.Column:
    return sa.Column("on_request", sa.Boolean(), server_default=sa.false(), nullable=False)


def upgrade() -> None:
    with op.batch_alter_table("products") as table:
        table.add_column(_flag())
        table.add_column(sa.Column("on_request_days", sa.String(length=60), nullable=True))
    with op.batch_alter_table("cart_items") as table:
        table.add_column(_flag())
        table.add_column(sa.Column("request_note", sa.Text(), nullable=True))
    with op.batch_alter_table("order_items") as table:
        table.add_column(_flag())
        table.add_column(sa.Column("request_note", sa.Text(), nullable=True))
        table.add_column(sa.Column("request_days", sa.String(length=60), nullable=True))
    with op.batch_alter_table("orders") as table:
        table.add_column(sa.Column("supplier_arrived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("orders") as table:
        table.drop_column("supplier_arrived_at")
    with op.batch_alter_table("order_items") as table:
        table.drop_column("request_days")
        table.drop_column("request_note")
        table.drop_column("on_request")
    with op.batch_alter_table("cart_items") as table:
        table.drop_column("request_note")
        table.drop_column("on_request")
    with op.batch_alter_table("products") as table:
        table.drop_column("on_request_days")
        table.drop_column("on_request")
