"""reservation_choice

Reserva com duas opcoes: retirar e pagar na loja, ou pagar pelo site e receber em casa. O pedido passa a
aceitar quem comprou no balcao sem ter conta.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-27 18:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0027"
down_revision: Union[str, Sequence[str], None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHOICES = "fulfillment IN ('pickup', 'delivery')"


def upgrade() -> None:
    with op.batch_alter_table("reservations") as table:
        # Vazio nas reservas antigas, feitas antes de o cliente poder escolher
        table.add_column(sa.Column("fulfillment", sa.String(length=16), nullable=True))
        table.add_column(sa.Column("unit_price", sa.Numeric(10, 2), nullable=True))
        table.create_check_constraint("ck_reservations_valid_fulfillment", _CHOICES)
    with op.batch_alter_table("orders") as table:
        table.alter_column("user_id", existing_type=sa.Integer(), nullable=True)
    # Cinco minutos nao bastam para cadastro, endereco e pagamento. Quem escolheu outro prazo fica com o seu
    op.execute("UPDATE store_settings SET reservation_ttl_minutes = 30 WHERE reservation_ttl_minutes = 5")


def downgrade() -> None:
    # Falha se ja houver venda de balcao sem conta: apagar a venda seria pior
    with op.batch_alter_table("orders") as table:
        table.alter_column("user_id", existing_type=sa.Integer(), nullable=False)
    with op.batch_alter_table("reservations") as table:
        table.drop_constraint("ck_reservations_valid_fulfillment", type_="check")
        table.drop_column("unit_price")
        table.drop_column("fulfillment")
