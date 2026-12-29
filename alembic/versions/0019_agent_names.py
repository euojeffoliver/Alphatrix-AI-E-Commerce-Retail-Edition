"""agent_names

Dois agentes com nome que diz o que fazem: Informacoes da operacao e Agendamento de recebimento.

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-25 18:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import context, op

from app.database.agent_names import rename_agents


# revision identifiers, used by Alembic.
revision: str = "0019"
down_revision: Union[str, Sequence[str], None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NAMES = {"institutional": "operation_info", "delivery": "receiving_schedule"}


def _rename(names: dict[str, str]) -> None:
    if context.is_offline_mode():
        op.execute("-- Os nomes gravados so mudam ao rodar a migration conectada ao banco")
        return
    rename_agents(op.get_bind(), names)


def upgrade() -> None:
    _rename(_NAMES)


def downgrade() -> None:
    _rename({new: old for old, new in _NAMES.items()})
