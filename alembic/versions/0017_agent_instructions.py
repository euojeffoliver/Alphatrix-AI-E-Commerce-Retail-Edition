"""agent_instructions

Versoes do jeito de atender de cada agente. Sem nenhuma em uso, vale o .md do projeto.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-24 23:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0017"
down_revision: Union[str, Sequence[str], None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "agent_instructions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("agent", sa.String(length=48), nullable=False),
        sa.Column("guidance", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("source IN ('gestor', 'ia')", name="ck_agent_instructions_valid_source"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_instructions_agent", "agent_instructions", ["agent"])
    op.create_index(
        "uq_agent_instructions_active", "agent_instructions", ["agent"], unique=True,
        sqlite_where=sa.text("is_active"), postgresql_where=sa.text("is_active"),
    )


def downgrade() -> None:
    op.drop_table("agent_instructions")
