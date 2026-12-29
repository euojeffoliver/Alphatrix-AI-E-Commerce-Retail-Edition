"""A troca de nome de dois agentes nao pode perder uso, instrucoes nem modelo proprio."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text

from app.config import get_settings
from app.database.session import DatabaseManager

TRIAGE = '- "sales": preço.\n- "delivery": entregas.\n- "institutional": horário e entrega ("delivery").'


@pytest.mark.sqlite_only
def test_names_change_and_come_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{tmp_path / 'nomes.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0018")
    db = DatabaseManager(url)
    now = "'2026-12-25 10:00:00'"
    with db.engine.begin() as conn:
        for agent in ("institutional", "delivery", "sales"):
            conn.execute(text(
                "INSERT INTO ai_usage_events (created_at, agent, model, input_tokens, output_tokens, latency_ms)"
                f" VALUES ({now}, '{agent}', 'm', 1, 1, 1)"
            ))
        for agent, guidance in (("institutional", "Diga o nome da loja."), ("orchestrator", TRIAGE)):
            conn.execute(
                text(
                    "INSERT INTO agent_instructions (agent, guidance, source, is_active, created_at, updated_at)"
                    f" VALUES (:agent, :guidance, 'gestor', 1, {now}, {now})"
                ),
                {"agent": agent, "guidance": guidance},
            )
        conn.execute(
            text(f"INSERT INTO app_settings (key, value_json, created_at, updated_at) VALUES ('ai_models', :v, {now}, {now})"),
            {"v": '{"chat": null, "agents": {"delivery": {"provider": "groq", "model": "x"}, "sales": {"provider": "openai", "model": "y"}}}'},
        )

    def read() -> tuple[list[str], dict[str, str], str]:
        with db.engine.connect() as conn:
            usage = sorted(conn.execute(text("SELECT agent FROM ai_usage_events")).scalars())
            texts = {row[0]: row[1] for row in conn.execute(text("SELECT agent, guidance FROM agent_instructions"))}
            return usage, texts, conn.execute(text("SELECT value_json FROM app_settings")).scalar_one()

    before = read()
    command.upgrade(cfg, "head")
    usage, texts, models = read()
    assert usage == ["operation_info", "receiving_schedule", "sales"]
    assert texts["operation_info"] == "Diga o nome da loja."
    assert '"receiving_schedule": entregas' in texts["orchestrator"] and '"operation_info": horário' in texts["orchestrator"]
    assert '("delivery")' in texts["orchestrator"]
    assert '"receiving_schedule"' in models and '"delivery"' not in models and '"sales"' in models

    command.downgrade(cfg, "0018")
    assert read()[:2] == before[:2]
    # Instalacao local, sem Alembic: a troca acontece ao ligar e a segunda vez nao muda nada
    db.init_db()
    assert read()[:2] == (usage, texts)
    db.init_db()
    assert read()[:2] == (usage, texts)
    db.dispose()
    get_settings.cache_clear()
