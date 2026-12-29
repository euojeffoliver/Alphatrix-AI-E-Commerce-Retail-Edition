"""Recrutamento sem idade nem teste de personalidade, e a migracao que apaga o que havia."""

from __future__ import annotations

import json
from pathlib import Path

from alembic import command
from alembic.config import Config
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.models import Candidate
from app.database.session import create_database_manager
from tests.seed_fixtures import login_admin_with_2fa


@pytest.mark.sqlite_only
def test_migration_0008_drops_disc_enneagram_columns_and_scrubs_legacy_age_data(
    tmp_path: Path,
) -> None:
    """Migration 0008 limpa idade/DISC/Eneagrama de registros existentes e remove colunas com downgrade seguro."""
    db_file = tmp_path / "privacy_0008.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    # Sobe ate 0007 (estado anterior a remocao) e insere um candidato legado com idade, DISC e Eneagrama
    command.upgrade(cfg, "0007")
    dbm = create_database_manager(
        Settings(_env_file=None, app_env="testing", database_url=f"sqlite:///{db_file}", redis_url=None)
    )
    try:
        cols_before = {col["name"] for col in inspect(dbm.engine).get_columns("candidates")}
        assert "disc_profile" in cols_before
        assert "enneagram_profile" in cols_before

        with dbm.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO candidates ("
                    "full_name, email, phone, position_applied, experience_summary, "
                    "interview_answers_json, disc_profile, enneagram_profile, evaluation_summary, "
                    "status, created_at, updated_at"
                    ") VALUES ("
                    ":name, :email, :phone, :pos, :exp, :answers, :disc, :ennea, :summary, "
                    "'talent_bank', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP"
                    ")"
                ),
                {
                    "name": "Candidato Legado",
                    "email": "legado@alphatrix.local",
                    "phone": "11999990000",
                    "pos": "Vendas",
                    "exp": "3 anos de varejo",
                    "answers": json.dumps(
                        {
                            "full_name": "Candidato Legado",
                            "age": 31,
                            "idade": 31,
                            "disc": "Dominância (D)",
                            "enneagram_profile": "Tipo 3",
                            "stock_or_sales_experience": "3 anos de varejo",
                        },
                        ensure_ascii=False,
                    ),
                    "disc": "Dominância (D)",
                    "ennea": "Tipo 3 (Realizador)",
                    "summary": (
                        "Pré-entrevista concluída (Vendas). Idade: 31. "
                        "Experiência estoque/vendas: 3 anos de varejo. "
                        "Referência preliminar: DISC=Dominância (D); Eneagrama=Tipo 3. "
                        "Armazenado no banco de talentos e encaminhado ao responsável."
                    ),
                },
            )
    finally:
        dbm.dispose()

    # Aplica migration 0008 -> deve apagar colunas e higienizar JSON/resumo sem perder experiencia
    command.upgrade(cfg, "0008")
    dbm2 = create_database_manager(
        Settings(_env_file=None, app_env="testing", database_url=f"sqlite:///{db_file}", redis_url=None)
    )
    try:
        cols_after = {col["name"] for col in inspect(dbm2.engine).get_columns("candidates")}
        assert "disc_profile" not in cols_after
        assert "enneagram_profile" not in cols_after

        with dbm2.engine.connect() as conn:
            row = conn.execute(
                text("SELECT interview_answers_json, evaluation_summary FROM candidates WHERE email = 'legado@alphatrix.local'")
            ).fetchone()
            assert row is not None
            answers = json.loads(row[0]) if isinstance(row[0], str) else row[0]
            summary = row[1] or ""

            for forbidden_key in ("age", "idade", "disc", "disc_profile", "enneagram", "enneagram_profile"):
                assert forbidden_key not in answers
            assert answers.get("stock_or_sales_experience") == "3 anos de varejo"
            assert "Idade:" not in summary
            assert "DISC=" not in summary
            assert "Eneagrama" not in summary
            assert "banco de talentos" in summary
    finally:
        dbm2.dispose()

    # Garante reversibilidade da migration (downgrade 0007 e upgrade head)
    command.downgrade(cfg, "0007")
    command.upgrade(cfg, "head")


def test_recruitment_flow_and_admin_panel_never_collect_or_expose_age_disc_enneagram(
    seeded_client: TestClient,
) -> None:
    """Mesmo se o candidato citar idade espontaneamente, o sistema nao armazena idade nem gera DISC/Eneagrama."""
    # Fluxo deterministico: o teste nao depende de chave do Gemini
    state = seeded_client.app.state
    state.chat_service = ChatService(
        settings=state.settings, rag_service=state.rag_service, use_configured_llm=False
    )
    step1 = seeded_client.post(
        "/api/v1/chat/message",
        json={"message": "Quero enviar meu currículo para trabalhar na loja"},
    )
    assert step1.status_code == 200
    msg1 = step1.json()["response"].lower()
    assert "idade" not in msg1
    assert "disc" not in msg1
    assert "eneagrama" not in msg1

    step2 = seeded_client.post(
        "/api/v1/chat/message",
        json={
            "session_id": step1.json()["session_id"],
            "message": (
                "Meu nome é Carla Mendes, tenho 29 anos, e-mail carla.mendes@example.com, "
                "trabalhei 4 anos com estoque e atendimento ao cliente."
            ),
        },
    )
    assert step2.status_code == 200
    msg2 = step2.json()["response"].lower()
    assert "disc" not in msg2
    assert "eneagrama" not in msg2
    assert "29 anos" not in msg2
    assert "banco de talentos" in msg2

    with seeded_client.app.state.db_manager.session_factory() as db:
        cand = db.scalar(select(Candidate).where(Candidate.email == "carla.mendes@example.com"))
        assert cand is not None
        assert "age" not in (cand.interview_answers_json or {})
        assert "29 anos" not in (cand.experience_summary or "")
        assert "DISC" not in (cand.evaluation_summary or "")
        assert "Eneagrama" not in (cand.evaluation_summary or "")

    # Painel /admin e endpoint /api/v1/admin/operations nao expoem idade/DISC/Eneagrama
    assert login_admin_with_2fa(seeded_client).status_code == 200
    ops = seeded_client.get("/api/v1/admin/operations")
    assert ops.status_code == 200
    cands = ops.json()["candidates"]
    assert len(cands) >= 1
    carla = next(c for c in cands if c["email"] == "carla.mendes@example.com")
    assert "age" not in carla
    assert "disc_profile" not in carla
    assert "enneagram_profile" not in carla

    admin_html = seeded_client.get("/admin").text
    assert "DISC" not in admin_html
    assert "Eneagrama" not in admin_html
