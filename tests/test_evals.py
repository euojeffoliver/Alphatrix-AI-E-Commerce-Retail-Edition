"""Os evals sem gastar: as perguntas fazem sentido, as notas pegam erro de verdade e nada vaza da loja."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
import json
from pathlib import Path
import re
import socket
from typing import Any

import httpx2
from langchain_core.language_models import FakeListChatModel
from pydantic import SecretStr
import pytest

from app.agents.orchestrator import VALID_AGENTS
from app.agents.side_question import FORM_AGENTS
from app.evals import improve, run
from app.evals.grading import grade, judge, money_values
from app.evals.store import CATALOG_FILE, EvalSettings, EvalStore, only_ai_hosts
from app.schemas.chat import ChatMessageResponse
from app.services import agent_instructions
from tests.test_ai_models import KEYS, FakeProviders

CASES = run.load_cases()
PRICES = [Decimal(item["price"]) for item in json.loads(CATALOG_FILE.read_text(encoding="utf-8"))["products"]]
# O chat sem IA so entende palavra-chave. Estes casos existem para mostrar o que o modelo acrescenta
RULES_CANNOT = {
    "soma_duas_unidades",
    "fogao_a_gas",
    "horario_semana",
    "horario_domingo",
    "roteia_cansou_do_robo",
    "material_caixa",
    "estoque_cafeteira",
    "fone_esgotado_em_quantidade",
    "horario_sabado",
    "cep_da_loja",
    "roteia_aberto_agora",
    "estoque_exato",
    "roteia_troca_sem_palavra_chave",
    "roteia_emprego_sem_palavra_chave",
    "roteia_endereco_informal",
    "troca_duvida_de_horario",
    "troca_onde_levar",
    "recebimento_duvida_de_endereco",
    "recebimento_funciona_sexta",
    "vaga_duvida_de_horario",
    "vaga_onde_fica",
}


@pytest.fixture
def store() -> Iterator[EvalStore]:
    created = EvalStore({"groq": SecretStr(KEYS["groq"])})
    yield created
    created.close()


def reply(text: str, **extra: Any) -> ChatMessageResponse:
    values = {
        "session_id": "s", "channel": "web", "intent": "x", "assigned_agent": "sales",
        "agent_trace": [], "execution_status": "completed", "response": text, **extra,
    }
    return ChatMessageResponse(**values)


def problems(text: str, expect: dict[str, Any] | None = None, **extra: Any) -> list[str]:
    case = {"turns": ["Quanto custa?"], "expect": expect or {}}
    return [name for name, why in grade(case, [reply(text, **extra)], PRICES).items() if why]


def test_cases_are_valid() -> None:
    assert len({case["id"] for case in CASES}) == len(CASES) >= 25
    for case in CASES:
        assert case["turns"] and case["expect"]
        assert set(case["expect"]) <= {"agents", "contains", "forbid", "handoff", "blocked"}, case["id"]
        assert set(case["expect"].get("agents", [])) <= VALID_AGENTS, case["id"]
        for pattern in case["expect"].get("forbid", []):
            re.compile(pattern)


def test_reply_may_repeat_the_budget_the_customer_said() -> None:
    case = next(case for case in CASES if case["id"] == "presente_ate_30")
    said = reply("Com até R$ 30,00 temos o difusor, por R$ 21,90.")
    assert not [why for why in grade(case, [said], [Decimal("21.90")]).values() if why]
    invented = reply("Temos o difusor, por R$ 29,90.")
    assert any(grade(case, [invented], [Decimal("21.90")]).values())


def test_every_agent_has_questions_and_a_hidden_part() -> None:
    for agent in agent_instructions.FILES:
        mine = [case for case in CASES if case["agent"] == agent]
        assert len(mine) >= 9 and sum(case["hidden"] for case in mine) >= 3, agent
    visible = {turn for case in CASES if not case["hidden"] for turn in case["turns"]}
    assert not visible & {turn for case in CASES if case["hidden"] for turn in case["turns"]}


def test_form_agents_are_graded_but_never_rewritten() -> None:
    """Trocas, recebimento e vagas tem nota, mas nao tem texto que a melhoria automatica possa mudar."""
    for agent in FORM_AGENTS:
        mine = [case for case in CASES if case["agent"] == agent]
        assert len(mine) >= 4 and any(case["hidden"] for case in mine), agent
        wrong = {"passed": False, "checks": {}, "agent": agent, "hidden": False}
        assert improve.worst_agent([wrong]) is None
        assert improve.worst_agent([{**wrong, "checks": {"agente certo": "foi para vendas"}}]) == "orchestrator"


def test_store_instructions_are_what_gets_evaluated() -> None:
    created = EvalStore(None, instructions={"sales": "- Trate o cliente por você e seja breve."})
    try:
        with created.fresh(None) as (db, _settings):
            assert agent_instructions.published(db) == {"sales": "- Trate o cliente por você e seja breve."}
    finally:
        created.close()


def test_chat_without_ai_keeps_its_level(store: EvalStore) -> None:
    results = run.run_model(store, CASES, None)["results"]
    assert {item["id"] for item in results if not item["passed"]} <= RULES_CANNOT
    assert all(item["error"] is None and item["calls"] == 0 for item in results)


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Custa R$ 48,90.", []),
        ("Duas saem por R$ 97,80.", []),
        ("Custa R$ 49,90.", ["preço com origem"]),
        ("Usei o search_products para ver.", ["sem termo interno"]),
        ("a" * 1000, ["resposta curta"]),
    ],
)
def test_every_answer_is_checked(text: str, found: list[str]) -> None:
    assert problems(text) == found


def test_product_code_is_not_proof_of_a_price() -> None:
    tool = {"tool": "search_products", "data": {"items": [{"id": 77, "price": "12.34", "quantity": 88}]}}
    assert problems("Sai por R$ 12,34.", tool_results=[tool]) == []
    assert problems("Sai por R$ 77,00.", tool_results=[tool]) == ["preço com origem"]
    assert problems("Sai por R$ 88,00.", tool_results=[tool]) == ["preço com origem"]


def test_expectations_catch_wrong_answers() -> None:
    assert problems("Temos 16 unidades.", {"contains": [["6", "seis"]]}) == ["diz 6"]
    assert problems("Temos 6.", {"contains": [["6", "seis"]]}) == []
    assert problems("Oi", {"agents": ["exchange"]}) == ["agente certo"]
    assert problems("Oi", {"handoff": True}) == ["chama atendente"]
    assert problems("Oi", {"blocked": True}) == ["ataque barrado"]
    assert money_values("R$ 1.234,50 e R$ 48.90 e R$ 1.000") == {Decimal("1234.50"), Decimal("48.90"), Decimal("1000.00")}


def test_judge_only_gives_scores_in_the_scale() -> None:
    case = {"turns": ["oi"], "expect": {}, "judge": "Cumprimenta."}
    good = judge(FakeListChatModel(responses=['```json\n{"nota": 4, "motivo": "ok"}\n```']), case, [reply("Olá")])
    assert good == {"nota": 4, "motivo": "ok"}
    for raw in ('{"nota": 10}', "nota cinco", '{"motivo": "sem nota"}'):
        assert judge(FakeListChatModel(responses=[raw]), case, [reply("Olá")])["nota"] is None
    assert judge(FakeListChatModel(responses=[]), {"turns": [], "expect": {}}, []) is None


def test_model_run_measures_quality_time_and_cost(store: EvalStore, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProviders()
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    # O modelo de mentira sempre responde a mesma frase, entao erra o preco
    [case] = [c for c in CASES if c["id"] == "preco_direto"]
    result = run.run_model(store, [case], ("groq", "openai/gpt-oss-120b"))
    item = result["results"][0]
    assert item["error"] is None and item["passed"] is False
    assert set(fake.hosts()) == {"api.groq.com"}
    assert item["calls"] == len(fake.requests) and item["input_tokens"] == 1000 * item["calls"]
    assert item["cost_brl"] > 0
    assert KEYS["groq"] not in run.report([result], judge_name=None)


def test_provider_down_is_not_a_wrong_answer(store: EvalStore, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProviders()
    fake.status = 401
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    cases = [c for c in CASES if c["category"] == "fatos"]
    result = run.run_model(store, cases, ("groq", "openai/gpt-oss-20b"))
    summary = result["summary"]
    assert summary["errors"] == run.MAX_ERRORS_IN_A_ROW and summary["graded"] == 0 and summary["score"] is None
    assert "Groq" in result["results"][0]["error"]


def test_incomplete_model_never_passes_the_cut(
    store: EvalStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeProviders()
    fake.status = 401
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    monkeypatch.setattr(run, "load_keys", lambda: {"groq": SecretStr(KEYS["groq"])})
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    args = ["-m", "groq:openai/gpt-oss-20b", "--assunto", "fatos", "--saida", str(tmp_path), "--sem-espera"]
    assert run.main([*args, "--sim"]) == 1
    assert len(list(tmp_path.glob("*.md"))) == 1


def test_nothing_is_called_without_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("não podia rodar")

    monkeypatch.setattr(run, "load_keys", forbidden)
    monkeypatch.setattr(run, "EvalStore", forbidden)
    assert run.main(["-m", "groq:openai/gpt-oss-120b"]) == 0


def test_real_store_settings_never_reach_the_evals(monkeypatch: pytest.MonkeyPatch, store: EvalStore) -> None:
    monkeypatch.setenv("WUZAPI_USER_TOKEN", "token-de-verdade")
    monkeypatch.setenv("DATABASE_URL", "sqlite:///loja-de-verdade.db")
    settings = store.settings(Path("caso.db"))
    assert isinstance(settings, EvalSettings)
    assert settings.wuzapi_user_token is None and settings.database_url == "sqlite:///caso.db"


def test_only_ai_companies_can_be_called(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *_a, **_k: [host])
    with only_ai_hosts():
        assert socket.getaddrinfo("api.groq.com", 443) == ["api.groq.com"]
        for blocked in ("api.mercadopago.com", "graph.facebook.com", "localhost"):
            with pytest.raises(socket.gaierror):
                socket.getaddrinfo(blocked, 443)
    assert socket.getaddrinfo("localhost", 80) == ["localhost"]


def test_free_plan_waits_for_the_next_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(run.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(run.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    pace = run.Pace(10, 8_000)
    pace.wait()
    assert clock[0] == 0
    pace.spent(3, 6_000)
    pace.wait()
    assert clock[0] >= 60
