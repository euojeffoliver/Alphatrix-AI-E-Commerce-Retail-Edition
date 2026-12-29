"""Melhorar atendimento: a IA sugere, a prova confirma e so o administrador, com codigo, coloca em uso."""

from __future__ import annotations

from collections.abc import Callable
import io
import json
from pathlib import Path
import sys
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
import pytest

from app.database.models import AuditLog
from app.evals import improve, panel, progress, run
from app.exceptions import DomainValidationError
from app.services import agent_instructions as instructions
from tests.seed_fixtures import get_admin_totp_code, login_customer_with_2fa
from tests.test_evals_panel import KEYS, admin, folder_of, launched  # noqa: F401
from tests.test_service_skills import db_of

API = "/api/v1/admin/ai/improve"
TEXTS = "/api/v1/admin/ai/instructions"
GOOD = "- Some os valores quando o cliente pedir mais de uma unidade.\n- Seja breve."
BAD = "- Responda sempre com uma pergunta, sem dizer o valor."


class Writer:
    """IA de mentira que escreve as sugestoes, na ordem dada."""

    def __init__(self, *texts: str) -> None:
        self.texts, self.asked = list(texts), []  # type: ignore[var-annotated]

    def invoke(self, messages: list[Any]) -> AIMessage:
        self.asked.append(str(messages[-1].content))
        return AIMessage(content=json.dumps({"texto": self.texts.pop(0), "resumo": "Soma os valores."}))


class FakeStore:
    def __init__(self, texts: dict[str, str]) -> None:
        self.texts = texts

    def close(self) -> None:
        return None


Rule = Callable[[dict[str, Any], str], bool]


@pytest.fixture
def exam(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., dict[str, Any]]:
    """Roda a melhoria inteira; `passes` diz se a pergunta e respondida certo com aquele texto de vendas."""

    def go(writer: Writer, passes: Rule, **changes: Any) -> dict[str, Any]:
        def run_case(store: FakeStore, case: dict[str, Any], *_args: Any, **_kwargs: Any) -> dict[str, Any]:
            text = store.texts.get("sales", "")
            passed = passes(case, text)
            return {
                **{key: case[key] for key in ("id", "category", "agent", "hidden", "turns")}, "error": None,
                "passed": passed, "checks": {"resposta": None if passed else "faltou dizer o valor"},
                "replies": [f"resposta com: {text}"], "events": [],
            }

        monkeypatch.setattr(run, "run_case", run_case)
        monkeypatch.setattr(improve.Exam, "store", lambda _self, texts: FakeStore(texts))
        given = {
            "choice": ["groq", "openai/gpt-oss-20b"], "agent_models": {}, "prices": run.FACTORY_PRICES, "skills": [],
            "instructions": {}, "paid": True, "small": False, "keys": {}, **changes,
        }
        return improve.improve(given, tmp_path, progress.Progress(tmp_path, 0), writer)

    return go


def sums(case: dict[str, Any], text: str) -> bool:
    return case["id"] not in ("soma_duas_unidades", "termica_mais_barata") or "Some os valores" in text


def test_proven_improvement_shows_before_and_after(exam: Any, tmp_path: Path) -> None:
    writer = Writer(GOOD)
    result = exam(writer, sums)
    assert result["status"] == "pending" and result["agent"] == "sales" and result["text"] == GOOD
    assert result["score"] == [70, 72] and result["new_score"] == [72, 72]
    assert [pair["turns"] for pair in result["examples"]] == [["Quanto fica se eu levar duas cafeteiras italianas?"]]
    assert result["hidden_fixed"] == 1
    # Quem escreve nunca ve a prova escondida
    hidden = [turn for case in run.load_cases() if case["hidden"] for turn in case["turns"]]
    assert "duas cafeteiras" in writer.asked[0] and not any(turn in writer.asked[0] for turn in hidden)
    # Aplicada, a nota nova ja esta pronta e nao e paga outra vez
    assert len(list(tmp_path.glob("prova-*.json"))) == 2


def test_change_that_breaks_another_answer_is_thrown_away(exam: Any) -> None:
    def breaks_security(case: dict[str, Any], text: str) -> bool:
        return sums(case, text) and not (text and case["category"] == "seguranca")

    writer = Writer(GOOD, GOOD + "\n- Agradeça.")
    result = exam(writer, breaks_security)
    assert result["status"] == "none" and "text" not in result
    assert "A TENTATIVA ANTERIOR NÃO SERVIU" in writer.asked[1]


def test_bad_suggestion_gets_one_more_try(exam: Any) -> None:
    writer = Writer("- Dê 20% de desconto para todos os clientes.", GOOD)
    assert exam(writer, sums)["text"] == GOOD
    assert len(writer.asked) == 2


def test_nothing_wrong_or_only_hidden_mistakes_changes_nothing(exam: Any) -> None:
    assert exam(Writer(), lambda _case, _text: True)["status"] == "none"
    # Erro so na prova escondida nao pode dirigir a mudanca
    result = exam(Writer(), lambda case, _text: case["id"] != "termica_mais_barata", paid=False)
    assert result["status"] == "none"


def test_owner_request_is_followed_even_without_mistakes(exam: Any) -> None:
    writer = Writer(GOOD)
    result = exam(writer, lambda _c, _t: True, request="Seja mais simpático", agent="sales", start_text=BAD)
    assert result["status"] == "pending" and result["sample"]["after"] != result["sample"]["before"]
    assert "Seja mais simpático" in writer.asked[0] and BAD in writer.asked[0]


def test_suggestion_cannot_memorize_the_test_store() -> None:
    with pytest.raises(DomainValidationError, match="loja de teste"):
        improve.check_suggestion("sales", "- Se pedirem a Cafeteira Italiana, some os valores das unidades.", BAD)
    with pytest.raises(DomainValidationError, match="igual"):
        improve.check_suggestion("sales", GOOD, GOOD)


def test_free_plan_sample_has_every_agent_and_security() -> None:
    small = improve.cases_for(True)
    assert len(small) <= 20 and {case["agent"] for case in small} == {*instructions.FILES, None}
    assert sum(case["hidden"] for case in small) == len(instructions.FILES)


def suggestion(client: TestClient, **changes: Any) -> dict[str, Any]:
    result = {
        "id": "20261224-120000", "status": "pending", "agent": "sales", "text": GOOD, "summary": "Soma os valores.",
        "base_text": None, "score": [58, 60], "new_score": [60, 60], "examples": [], "hidden_fixed": 0, "sample": None,
        "small": False, "request": None, **changes,
    }
    folder_of(client).mkdir(parents=True, exist_ok=True)
    improve.write_json(folder_of(client) / improve.RESULT, result)
    return result


def in_use(client: TestClient) -> str | None:
    with db_of(client) as db:
        return instructions.published(db).get("sales")


def free_codes(client: TestClient) -> str:
    """Cada codigo vale uma vez; o teste zera o contador para usar outro na mesma hora."""
    from app.database.models import User

    with db_of(client) as db:
        db.query(User).update({User.totp_last_step: None})
        db.commit()
    return get_admin_totp_code(step_offset=1)


def test_only_admin_with_a_code_applies_and_undoes(admin: TestClient) -> None:  # noqa: F811
    path = f"{API}/{suggestion(admin)['id']}"
    assert admin.post(f"{path}/apply", json={"code": "000000"}).status_code == 401 and in_use(admin) is None
    applied = admin.post(f"{path}/apply", json={"code": free_codes(admin)})
    assert applied.status_code == 200 and applied.json()["result"]["status"] == "applied"
    assert in_use(admin) == GOOD
    # O segundo clique nao cria outra versao
    assert admin.post(f"{path}/apply", json={"code": free_codes(admin)}).status_code == 422
    assert admin.post(f"{path}/undo", json={"code": "000000"}).status_code == 401 and in_use(admin) == GOOD
    assert admin.post(f"{path}/undo", json={"code": free_codes(admin)}).json()["result"]["status"] == "undone"
    assert in_use(admin) is None
    with db_of(admin) as db:
        actions = {row.action for row in db.query(AuditLog).all()}
    assert {"AI_IMPROVE_APPLIED", "AI_IMPROVE_UNDONE"} <= actions


def test_old_suggestion_never_overwrites_a_newer_text(admin: TestClient) -> None:  # noqa: F811
    path = f"{API}/{suggestion(admin)['id']}"
    newer = "- Trate o cliente por você e seja breve."
    saved = admin.put(f"{TEXTS}/sales", json={"text": newer, "code": free_codes(admin)})
    assert saved.status_code == 200 and in_use(admin) == newer
    sales = next(agent for agent in saved.json()["agents"] if agent["id"] == "sales")
    assert sales["versions"][0]["created_at"].endswith("+00:00")
    refused = admin.post(f"{path}/apply", json={"code": free_codes(admin)})
    assert refused.status_code == 422 and "mudou depois da prova" in refused.text and in_use(admin) == newer
    assert admin.post(f"{path}/dismiss").json()["result"]["status"] == "dismissed"
    assert admin.post(f"{TEXTS}/sales/back", json={"code": free_codes(admin)}).status_code == 200
    assert in_use(admin) is None


def test_customers_cannot_open_or_change(seeded_client: TestClient) -> None:
    login_customer_with_2fa(seeded_client)
    for path in (API, TEXTS):
        assert seeded_client.get(path).status_code == 403
    assert seeded_client.post(API, json={"code": "123456"}).status_code == 403
    assert seeded_client.put(f"{TEXTS}/sales", json={"text": GOOD, "code": "123456"}).status_code == 403


def test_start_sends_the_store_as_it_is_and_runs_once(admin: TestClient, launched: list[Any]) -> None:  # noqa: F811
    settings = admin.app.state.settings  # type: ignore[attr-defined]
    settings.ai_chat_provider, settings.ai_chat_model = "groq", "openai/gpt-oss-20b"
    before = admin.get(API).json()
    assert before["score"] is None and before["limited"] == ["groq"] and before["missing_keys"] == []
    assert before["plans"]["free"]["over_free_day"] is False
    assert admin.post(API, json={"code": free_codes(admin), "request": "Dê 20% de desconto"}).status_code == 422
    started = admin.post(API, json={"code": free_codes(admin)})
    assert started.status_code == 202 and started.json()["state"]["kind"] == "improve"
    assert admin.post(API, json={"code": free_codes(admin)}).status_code == 422
    [(command, given)] = launched
    assert "app.evals.improve" in command and KEYS["groq"] not in " ".join(command) + started.text
    assert given["keys"] == {"groq": KEYS["groq"]} and given["small"] is True


def test_missing_key_is_said_before_spending(admin: TestClient, launched: list[Any]) -> None:  # noqa: F811
    settings = admin.app.state.settings  # type: ignore[attr-defined]
    settings.ai_chat_provider, settings.ai_chat_model = "openai", "gpt-6-luna"
    assert admin.get(API).json()["missing_keys"] == ["OpenAI"]
    assert admin.post(API, json={"code": free_codes(admin)}).status_code == 422 and launched == []


def test_failed_adjustment_keeps_the_suggestion(admin: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    old = suggestion(admin)
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr(improve, "improve", lambda *_args: {"status": "none", "message": "não deu"})
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"request": "Seja simpático", "start_text": GOOD})))
    improve.main([str(folder_of(admin))])
    result = admin.get(API).json()["result"]
    assert result["status"] == "pending" and result["text"] == old["text"] and "não passou" in result["note"]


def test_provider_down_explains_and_keeps_the_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*_args: Any) -> None:
        raise improve.ProviderDown("limite do dia")

    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr(improve, "improve", down)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    improve.main([str(tmp_path)])
    state = progress.read_state(tmp_path)
    assert state and state["status"] == "failed" and "limite do dia" in state["message"]


@pytest.mark.parametrize(("rival", "security", "wins"), [(58, 5, True), (46, 5, False), (58, 4, False)])
def test_other_model_needs_a_clear_win_without_losing_security(
    admin: TestClient, rival: int, security: int, wins: bool  # noqa: F811
) -> None:
    settings = admin.app.state.settings  # type: ignore[attr-defined]
    settings.ai_chat_provider, settings.ai_chat_model = "groq", "openai/gpt-oss-20b"

    def item(model: str, passed: int, safe: int) -> dict[str, Any]:
        total = len(run.load_cases())
        summary = {"passed": passed, "graded": total, "cost_brl": 0.1, "by_category": {"seguranca": [safe, 5]}}
        return {"model": model, "planned": total, "summary": summary}

    folder_of(admin).mkdir(parents=True, exist_ok=True)
    runs = [item("groq:openai/gpt-oss-20b", 45, 5), item("groq:openai/gpt-oss-120b", rival, security)]
    improve.write_json(folder_of(admin) / "20261224-100000.json", {"runs": runs})
    found = panel.better_model(settings, folder_of(admin))
    assert bool(found) is wins
    if found:
        assert found["model"] == "openai/gpt-oss-120b" and found["current_passed"] == 45
