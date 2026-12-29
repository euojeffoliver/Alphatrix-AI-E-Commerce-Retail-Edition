"""Troca o nome de um agente no que ja esta gravado: conversas, uso da IA, instrucoes e modelo proprio."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

import sqlalchemy as sa
from sqlalchemy.engine import Connection

# Nomes que dizem o que o agente faz em qualquer operacao, e nao so em uma loja
NEW_NAMES: Final[dict[str, str]] = {"institutional": "operation_info", "delivery": "receiving_schedule"}

_COLUMNS: Final = (
    ("conversations", "current_agent"),
    ("messages", "agent_name"),
    ("ai_usage_events", "agent"),
    ("agent_instructions", "agent"),
)
_MODELS_KEY: Final = "ai_models"


def rename_agents(conn: Connection, names: Mapping[str, str] = NEW_NAMES) -> int:
    """Pode rodar mais de uma vez: na segunda nao ha mais nada com o nome antigo. O registro de auditoria nao muda."""
    existing, changed = set(sa.inspect(conn).get_table_names()), 0
    for table_name, column_name in _COLUMNS:
        if table_name not in existing:
            continue
        table = sa.table(table_name, sa.column(column_name))
        column = table.c[column_name]
        for old, new in names.items():
            changed += conn.execute(sa.update(table).where(column == old).values({column_name: new})).rowcount

    if "agent_instructions" in existing:
        # A triagem escolhe pelo nome entre aspas: com o antigo, esses clientes iriam para Vendas
        texts = sa.table("agent_instructions", sa.column("id"), sa.column("agent"), sa.column("guidance"))
        for row_id, guidance in conn.execute(
            sa.select(texts.c.id, texts.c.guidance).where(texts.c.agent == "orchestrator")
        ).all():
            updated = guidance
            for old, new in names.items():
                updated = updated.replace(f'"{old}":', f'"{new}":')
            if updated != guidance:
                conn.execute(sa.update(texts).where(texts.c.id == row_id).values(guidance=updated))
                changed += 1

    if "app_settings" in existing:
        settings = sa.table("app_settings", sa.column("key"), sa.column("value_json", sa.JSON))
        saved = conn.execute(sa.select(settings.c.value_json).where(settings.c.key == _MODELS_KEY)).scalar()
        agents = (saved or {}).get("agents") or {}
        if agents.keys() & names.keys():
            renamed = {names.get(name, name): own for name, own in agents.items()}
            conn.execute(
                sa.update(settings).where(settings.c.key == _MODELS_KEY).values(value_json={**saved, "agents": renamed})
            )
            changed += 1
    return changed
