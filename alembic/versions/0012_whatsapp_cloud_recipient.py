"""whatsapp_cloud_recipient

Quem usa nome de usuario no WhatsApp chega pela API oficial com um ID maior que um telefone.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-23 21:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: Union[str, Sequence[str], None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE = "notification_dispatch_logs"


def _resize(old: int, new: int) -> None:
    with op.batch_alter_table(_TABLE) as batch:
        batch.alter_column(
            "recipient_phone",
            existing_type=sa.String(old),
            type_=sa.String(new),
            existing_nullable=True,
        )


def upgrade() -> None:
    _resize(32, 160)


def downgrade() -> None:
    op.execute(
        sa.text(f"UPDATE {_TABLE} SET recipient_phone = NULL WHERE length(recipient_phone) > 32")
    )
    _resize(160, 32)
