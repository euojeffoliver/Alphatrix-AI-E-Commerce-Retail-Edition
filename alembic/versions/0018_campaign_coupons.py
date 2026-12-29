"""campaign_coupons

Cupom pessoal da campanha: um por conta e por campanha, criado quando o cliente usa o carrinho.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-25 12:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0018"
down_revision: Union[str, Sequence[str], None] = "0017"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("coupons") as batch:
        batch.add_column(sa.Column("campaign_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("user_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_coupons_campaign_id_campaigns", "campaigns", ["campaign_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_foreign_key("fk_coupons_user_id_users", "users", ["user_id"], ["id"], ondelete="CASCADE")
        batch.create_index("uq_coupons_campaign_user", ["campaign_id", "user_id"], unique=True)


def downgrade() -> None:
    # Sem o dono e a campanha, o cupom pessoal viraria um cupom comum valendo para qualquer um
    op.execute("DELETE FROM coupons WHERE campaign_id IS NOT NULL")
    with op.batch_alter_table("coupons") as batch:
        batch.drop_index("uq_coupons_campaign_user")
        batch.drop_constraint("fk_coupons_user_id_users", type_="foreignkey")
        batch.drop_constraint("fk_coupons_campaign_id_campaigns", type_="foreignkey")
        batch.drop_column("user_id")
        batch.drop_column("campaign_id")
