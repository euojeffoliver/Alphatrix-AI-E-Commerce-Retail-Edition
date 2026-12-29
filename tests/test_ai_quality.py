"""Acompanhamento da IA: passo a passo das mensagens, numeros, avisos ao dono e limpeza."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from typing import Any

import pytest
from sqlalchemy import func, select

from app.agents.chat_service import ChannelEnvelope
from app.core import turn_trace
from app.database.models import AITurnTrace, AIUsageEvent
from app.services import ai_quality_service as quality
from app.services import ai_usage_service as usage
from app.services import store_maintenance
from app.services.service_skills import TOOL_NAME
from app.tools.registry import ToolContext, build_all_tools
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_ai_models import FakeProviders, fake, shop, use  # noqa: F401
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/ai/quality"
CHAT = "/api/v1/chat/message"


@pytest.fixture(autouse=True)
def empty_queues():
    for queue in (usage._pending, quality._pending):
        queue.clear()
    yield
    for queue in (usage._pending, quality._pending):
        queue.clear()


def add_turns(store: Store, *turns: dict[str, Any]) -> None:  # noqa: F811
    base = {
        "created_at": datetime.now(timezone.utc), "conversation_hash": "a" * 24, "channel": "web", "agent": "sales",
        "outcome": "answered", "check_result": None, "error_type": None, "total_ms": 1000, "steps_json": [],
    }
    with store.db() as db:
        db.add_all(AITurnTrace(**{**base, **turn}) for turn in turns)
        db.commit()


def add_calls(store: Store, model: str, errors: list[bool], agent: str = "sales") -> None:  # noqa: F811
    for failed in errors:
        usage.record_usage(
            model=model, started=time.perf_counter(), error=TimeoutError() if failed else None, agent=agent
        )
    with store.db() as db:
        usage.flush_usage(db)


def problems(store: Store) -> list[str]:  # noqa: F811
    with store.db() as db:
        return [problem.kind for problem in quality.find_problems(db)]


def test_steps_are_kept_without_the_conversation(shop: Store, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(shop.client.app.state.chat_service, "_use_configured_llm", False)
    reply = shop.client.post(CHAT, json={"message": "Meu nome é Joaquina, quero comprar o AX-001"}).json()
    data = shop.client.get(URL).json()
    assert data["messages"] == data["conversations"] == 1 and data["errors"] == 0
    (turn,) = data["recent"]
    assert turn["agent"] == reply["assigned_agent"] and turn["outcome"] == "answered"
    kinds = [(step["kind"], step["name"]) for step in turn["steps"]]
    assert kinds[0] == ("agent", "orchestrator") and ("agent", "sales") in kinds
    assert [name for kind, name in kinds if kind == "tool"] == [item["tool"] for item in reply["tool_results"]]
    with shop.db() as db:
        row = db.scalars(select(AITurnTrace)).one()
        saved = json.dumps([row.steps_json, row.conversation_hash, row.channel], ensure_ascii=False)
    assert "Joaquina" not in saved and "AX-001" not in saved and reply["session_id"] not in saved


def test_ai_down_shows_the_step_that_failed(
    shop: Store, fake: FakeProviders, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    use(shop, "chat", "openai", "gpt-6-luna")
    service = shop.client.app.state.chat_service
    monkeypatch.setattr(service, "_use_configured_llm", True)
    monkeypatch.setattr(service, "_injected_llm", None)
    fake.status = 401
    envelope = ChannelEnvelope(text="oi, tem caneta?", session_id="wuzapi_5511999990000", channel="whatsapp_wuzapi")
    with shop.db() as db:
        service.process_message(db, envelope=envelope)
        # A equipe assumiu a conversa: a IA nao participa mais e nada e contado
        service.process_message(db, envelope=envelope)
    assert shop.client.post(CHAT, json={"message": "oi"}).status_code == 500
    data = shop.client.get(URL, params={"only_problems": True}).json()
    assert data["errors"] == data["messages"] == 2 and data["to_human"] == 1
    site, whatsapp = data["recent"]
    assert site["error_type"] and whatsapp["channel"] == "whatsapp_wuzapi"
    for turn in (site, whatsapp):
        assert turn["outcome"] == "error"
        assert {step["kind"] for step in turn["steps"] if step["error"]} == {"agent", "model"}
        assert "gpt-6-luna" in {step["name"] for step in turn["steps"]}


def test_numbers_count_what_the_checker_did(store: Store) -> None:  # noqa: F811
    old = datetime.now(timezone.utc) - timedelta(days=3)
    add_turns(
        store,
        *[{"total_ms": 1000 + i, "check_result": "approved"} for i in range(18)],
        {"total_ms": 9000, "check_result": "fixed"},
        {"total_ms": 30000, "check_result": "blocked", "outcome": "human", "conversation_hash": "b" * 24},
        {"outcome": "refused", "total_ms": 1},
        {"check_result": "rewritten", "created_at": old},
    )
    login_admin_with_2fa(store.client)
    data = store.client.get(URL, params={"days": 1}).json()
    assert data["messages"] == 21 and data["conversations"] == 2 and data["to_human"] == 1 and data["attacks"] == 1
    assert data["checks"] == {"approved": 18, "kept": 0, "fixed": 1, "rewritten": 0, "blocked": 1}
    assert data["typical_ms"] < 1100 and data["slowest_ms"] == 9000
    assert store.client.get(URL).json()["checks"]["rewritten"] == 1
    only = store.client.get(URL, params={"days": 1, "only_problems": True}).json()
    assert [turn["check"] for turn in only["recent"]] == ["blocked", "fixed"] and only["messages"] == 21


def test_worst_result_of_the_message_wins() -> None:
    with turn_trace.trace_turn() as turn:
        turn_trace.note_check("rewritten")
        turn_trace.note_check("approved")
    assert turn.check == "rewritten" and [item["name"] for item in turn.steps] == ["rewritten", "approved"]
    # Fora de uma conversa nada e guardado
    turn_trace.note_check("blocked")
    assert turn_trace.current_turn() is None and turn.check == "rewritten"


def test_provider_down_is_one_warning(store: Store) -> None:  # noqa: F811
    add_calls(store, "gpt-6-luna", [True, True])
    assert problems(store) == []
    add_calls(store, "gpt-6-luna", [True])
    add_calls(store, "claude-haiku-5-5", [True, False, True])
    # Teste de modelo no painel falha de proposito e nao e atendimento
    add_calls(store, "openai/gpt-oss-20b", [True] * 5, agent="teste_conexao")
    add_turns(store, *[{"outcome": "error"}] * 4)
    assert problems(store) == ["provider:OpenAI"]


def test_many_errors_and_slow_answers_warn(store: Store) -> None:  # noqa: F811
    add_turns(store, *[{"outcome": "error"}] * 2, *[{"total_ms": 25_000}] * 4)
    assert problems(store) == []
    add_turns(store, {"outcome": "error"}, {"total_ms": 25_000})
    assert problems(store) == ["errors", "slow"]


def test_owner_is_warned_once_and_can_turn_it_off(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    sent: list[str] = []
    monkeypatch.setattr(store_maintenance, "notify_owner", lambda *_a, subject, **_k: sent.append(subject))
    add_turns(store, *[{"outcome": "error"}] * 3)
    for _ in range(3):
        with store.db() as db:
            store_maintenance.run_store_maintenance(db, store.settings)
    assert sent == ["Muitas mensagens sem resposta da IA"]
    login_admin_with_2fa(store.client)
    body = {"alerts": False, "slow_seconds": 10, "keep_days": 30, "keep_conversations_days": 365}
    assert store.client.put(f"{URL}/settings", json=body).json() == body
    assert problems(store) == []


def test_old_records_are_deleted_and_the_month_stays(store: Store) -> None:  # noqa: F811
    now = datetime.now(timezone.utc)
    add_turns(store, {"created_at": now - timedelta(days=91)}, {"created_at": now - timedelta(days=89)})
    add_calls(store, "gpt-6-luna", [False, False])
    with store.db() as db:
        db.scalars(select(AIUsageEvent)).first().created_at = now - timedelta(days=401)
        db.commit()
        store_maintenance.run_store_maintenance(db, store.settings)
        assert db.scalar(select(func.count(AITurnTrace.id))) == 1
        assert db.scalar(select(func.count(AIUsageEvent.id))) == 1


def test_only_an_admin_sees_and_changes(store: Store) -> None:  # noqa: F811
    assert store.client.get(URL).status_code in (401, 403)
    good = {"alerts": True, "slow_seconds": 20, "keep_days": 90}
    assert store.client.put(f"{URL}/settings", json=good).status_code in (401, 403)
    login_admin_with_2fa(store.client)
    for wrong in ({"slow_seconds": 1}, {"keep_days": 5}, {"keep_conversations_days": 7}):
        assert store.client.put(f"{URL}/settings", json={**good, **wrong}).status_code == 422
    assert store.client.get(URL, params={"days": 999}).status_code == 422


def test_every_tool_has_a_name_the_manager_understands() -> None:
    screen = Path("app/frontend/static/js/admin/ai_quality.js").read_text(encoding="utf-8")
    names = [*build_all_tools(ToolContext(db=None, rag_service=None, session_id="x")), TOOL_NAME]
    assert [name for name in names if f"{name}: \"" not in screen] == []
