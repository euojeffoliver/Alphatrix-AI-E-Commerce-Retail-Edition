"""ai_turn_traces

Passo a passo de cada mensagem atendida pela IA, sem o texto da conversa.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-25 21:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0020"
down_revision: Union[str, Sequence[str], None] = "0019"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_turn_traces",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("conversation_hash", sa.String(length=24), nullable=False),
        sa.Column("channel", sa.String(length=40), nullable=False),
        sa.Column("agent", sa.String(length=48), nullable=False),
        sa.Column("outcome", sa.String(length=16), nullable=False),
        sa.Column("check_result", sa.String(length=16), nullable=True),
        sa.Column("error_type", sa.String(length=80), nullable=True),
        sa.Column("total_ms", sa.Integer(), nullable=False),
        sa.Column("steps_json", sa.JSON(), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('answered', 'human', 'refused', 'error')", name="ck_ai_turn_traces_valid_outcome"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ai_turn_traces_created_at", "ai_turn_traces", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_ai_turn_traces_created_at", table_name="ai_turn_traces")
    op.drop_table("ai_turn_traces")
