"""mercadopago_production_token

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-22 17:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Permite connection_mode='production_token' para credenciais reais do Mercado Pago."""
    with op.batch_alter_table("mercadopago_connections", schema=None) as batch_op:
        batch_op.drop_constraint("ck_mp_connection_valid_mode", type_="check")
        batch_op.create_check_constraint(
            "ck_mp_connection_valid_mode",
            "connection_mode IN ('oauth_sandbox', 'oauth_production', 'sandbox_token', 'production_token', 'local_sandbox')",
        )


def downgrade() -> None:
    """Reverte constraint de connection_mode para os quatro modos originais."""
    if not context.is_offline_mode():
        op.execute(
            sa.text(
                "UPDATE mercadopago_connections "
                "SET connection_mode = 'sandbox_token', sandbox_enabled = TRUE "
                "WHERE connection_mode = 'production_token'"
            )
        )

    with op.batch_alter_table("mercadopago_connections", schema=None) as batch_op:
        batch_op.drop_constraint("ck_mp_connection_valid_mode", type_="check")
        batch_op.create_check_constraint(
            "ck_mp_connection_valid_mode",
            "connection_mode IN ('oauth_sandbox', 'oauth_production', 'sandbox_token', 'local_sandbox')",
        )
