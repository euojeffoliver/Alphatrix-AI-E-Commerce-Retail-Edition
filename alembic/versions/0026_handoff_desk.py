"""handoff_desk

Atendimento humano dentro do sistema: resumo da conversa, quem assumiu e quando a tela foi vista.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-27 12:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0026"
down_revision: Union[str, Sequence[str], None] = "0025"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("human_handoffs") as table:
        table.add_column(sa.Column("summary", sa.Text(), nullable=True))
        table.add_column(sa.Column("recipient_id", sa.Integer(), nullable=True))
        table.add_column(sa.Column("seen_at", sa.DateTime(timezone=True), nullable=True))
        table.create_foreign_key(
            "fk_human_handoffs_recipient_id",
            "notification_recipients",
            ["recipient_id"],
            ["id"],
            ondelete="SET NULL",
        )
        table.create_index("ix_human_handoffs_recipient_id", ["recipient_id"])


def downgrade() -> None:
    with op.batch_alter_table("human_handoffs") as table:
        table.drop_index("ix_human_handoffs_recipient_id")
        table.drop_constraint("fk_human_handoffs_recipient_id", type_="foreignkey")
        table.drop_column("seen_at")
        table.drop_column("recipient_id")
        table.drop_column("summary")
