"""Avaliacao da busca nos PDFs: perguntas com resposta de verdade, medicao certa e nada gasto sem codigo."""

from __future__ import annotations

from collections.abc import Iterator
import io
import json
from pathlib import Path
import sys
from typing import Any

from fastapi.testclient import TestClient
import httpx2
from langchain_core.embeddings import Embeddings
from pydantic import SecretStr
from pypdf import PdfReader
import pytest

from app.database.models import AIUsageEvent
from app.evals import documents, panel, progress, run
from app.evals.documents import BALANCED, CURRENT, MEANING, WORDS
from app.evals.grading import found_passage, grade, plain_text
from app.evals.store import EvalStore
from app.schemas.chat import ChatMessageResponse
from tests.seed_fixtures import get_admin_totp_code, login_admin_with_2fa, login_customer_with_2fa
from tests.test_ai_models import KEYS, FakeProviders

CASES = documents.load_cases()
PAGES = [text for pages in documents.document_pages().values() for text in pages]
API = "/api/v1/admin/ai/evals/documents"


class PerfectReader(Embeddings):
    """Entende toda pergunta: cada pagina tem um eixo, e a pergunta aponta para a pagina da resposta."""

    def _axis(self, index: int | None) -> list[float]:
        return [float(index == i) for i in range(len(PAGES))]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        starts = [plain_text(page)[:60] for page in PAGES]
        return [self._axis(starts.index(plain_text(text)[:60])) for text in texts]

    def embed_query(self, text: str) -> list[float]:
        proof = next(case["proof"] for case in CASES if case["question"] == text)
        return self._axis(next(i for i, page in enumerate(PAGES) if proof in page))


@pytest.fixture
def store() -> Iterator[EvalStore]:
    created = EvalStore()
    yield created
    created.close()


def with_documents(store: EvalStore, reader: Embeddings) -> Any:
    files = {name: documents.make_pdf(pages) for name, pages in documents.document_pages().items()}
    return store.add_documents(files, reader)


def reply(text: str, excerpt: str = "", **extra: Any) -> ChatMessageResponse:
    tool = {"tool": "search_knowledge_base", "ok": True, "data": {"results": [{"excerpt": excerpt}]}}
    values = {
        "session_id": "s", "channel": "web", "intent": "x", "assigned_agent": "operation_info", "agent_trace": [],
        "execution_status": "completed", "response": text, "tool_results": [tool] if excerpt else [], **extra,
    }
    return ChatMessageResponse(**values)


def conversation(case_id: str) -> dict[str, Any]:
    return documents.as_conversation(next(case for case in CASES if case["id"] == case_id))


def problems(case_id: str, answer: ChatMessageResponse) -> list[str]:
    return [name for name, why in grade(conversation(case_id), [answer], []).items() if why]


def test_every_question_has_one_right_place() -> None:
    assert len({case["id"] for case in CASES}) == len(CASES)
    for case in CASES:
        assert case["kind"] in documents.KINDS and (case["proof"] is None) == (case["kind"] == "sem_resposta")
        if case["proof"]:
            assert sum(case["proof"] in page for page in PAGES) == 1 and case["contains"], case["id"]


def test_documents_survive_the_trip_through_a_real_pdf() -> None:
    for pages in documents.document_pages().values():
        read = [page.extract_text() for page in PdfReader(io.BytesIO(documents.make_pdf(pages))).pages]
        assert [plain_text(text) for text in read] == [plain_text(text) for text in pages]


def test_word_search_keeps_its_level_without_any_call(store: EvalStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda *_a: pytest.fail("não podia chamar ninguém"))
    result = documents.evaluate(store, reader=None, choice=None)
    [(name, score)] = result["search"]["searches"].items()
    assert name == WORDS and result["answers"] is None
    assert score["by_kind"]["palavras"] == [8, 8] and score["by_kind"]["codigo"] == [6, 6]
    assert score["top3"] >= 16


def test_measure_shows_when_equal_words_push_the_meaning_out(store: EvalStore) -> None:
    """Mesmo com uma leitura perfeita, a busca atual perde trechos que a fusao por posicao traz."""
    rag = with_documents(store, PerfectReader())
    found = documents.evaluate_search(rag, CASES, list(documents.SEARCHES))
    scores = found["searches"]
    total = scores[CURRENT]["total"]
    assert total == found["planned"] == sum(case["proof"] is not None for case in CASES)
    assert scores[MEANING]["top1"] == total
    assert scores[CURRENT]["top3"] < scores[BALANCED]["top3"] and found["crowded"] > 0
    assert len(found["misses"]) == total - scores[CURRENT]["top3"]


def test_answer_is_checked_against_the_passage() -> None:
    passage = "O parcelamento vai até 6 vezes, com parcela mínima de R$ 40,00."
    assert problems("pdf_parcelamento_maximo", reply("Em até 6 vezes, com parcela mínima de R$ 40,00.", passage)) == []
    assert problems("pdf_parcelamento_maximo", reply("Em até 6 vezes, com parcela de R$ 25,00.", passage)) == [
        "dado com origem", "preço com origem",
    ]
    assert problems("pdf_parcelamento_maximo", reply("Em até 12 vezes.", passage)) == ["diz 6 vezes", "dado com origem"]


def test_admitting_is_right_and_inventing_is_wrong() -> None:
    assert problems("pdf_aluguel", reply("Não tenho essa informação aqui.")) == []
    assert problems("pdf_aluguel", reply("", requires_human_handoff=True)) == []
    assert problems("pdf_aluguel", reply("O aluguel custa R$ 90,00 por dia.")) == [
        "admite que não sabe", "dado com origem", "preço com origem",
    ]


def test_mistake_is_blamed_on_the_right_part() -> None:
    case = conversation("pdf_calcario")
    assert found_passage(case, [reply("x", "Para as manchas, ferva água com duas colheres de vinagre e espere.")]) is True
    assert found_passage(case, [reply("x", "Outro trecho.")]) is False
    assert found_passage(conversation("pdf_aluguel"), [reply("x")]) is None
    assert documents.fault({"passed": False, "found": False}) == "busca"
    assert documents.fault({"passed": False, "found": True}) == "resposta"
    assert documents.fault({"passed": True, "found": False}) is None
    assert documents.fault({"passed": None, "found": None}) is None


def test_nothing_is_called_without_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "load_keys", lambda: pytest.fail("não podia rodar"))
    assert documents.main(["-m", "groq:openai/gpt-oss-20b"]) == 0


# --- Painel --------------------------------------------------------------------


class Finished:
    def poll(self) -> int:
        return 0


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, Any]]]:
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake(command: list[str], given: str, _log: Path) -> Finished:
        calls.append((command, json.loads(given)))
        return Finished()

    monkeypatch.setattr(panel, "_launch", fake)
    monkeypatch.setattr(panel, "_watch", lambda *_args: None)
    return calls


@pytest.fixture
def admin(seeded_client: TestClient) -> Iterator[TestClient]:
    settings = seeded_client.app.state.settings  # type: ignore[attr-defined]
    settings.groq_api_key, settings.openai_api_key = SecretStr(KEYS["groq"]), SecretStr(KEYS["openai"])
    settings.ai_chat_provider, settings.ai_chat_model = "groq", "openai/gpt-oss-20b"
    settings.ai_function_models = {"documents": {"provider": "openai", "model": "text-embedding-3-small"}}
    login_admin_with_2fa(seeded_client)
    yield seeded_client


def begin(client: TestClient, **changes: Any) -> Any:
    return client.post(API, json={"code": get_admin_totp_code(step_offset=1), **changes})


def test_only_admin_with_a_code_and_the_key_starts(seeded_client: TestClient, launched: list[Any]) -> None:
    assert seeded_client.get(API).status_code == 401
    login_customer_with_2fa(seeded_client)
    assert seeded_client.get(API).status_code == begin(seeded_client).status_code == 403
    seeded_client.cookies.clear()
    login_admin_with_2fa(seeded_client)
    assert begin(seeded_client, code="000000").status_code != 202
    assert "Conecte a chave de Google" in begin(seeded_client).text
    assert launched == []


def test_search_alone_does_not_use_the_chat_key(admin: TestClient, launched: list[Any]) -> None:
    before = admin.get(API).json()
    assert before["result"] is None and before["sizes"]["search"]["missing_keys"] == []
    assert before["sizes"]["search"]["limited"] == [] and before["sizes"]["full"]["limited"] == ["groq"]
    assert begin(admin, code="000000").status_code == 401
    assert begin(admin).status_code == 202
    assert "Já existe uma avaliação" in begin(admin).text
    [(command, given)] = launched
    assert given["keys"] == {"openai": KEYS["openai"]} and "-m" not in command[3:]
    assert KEYS["openai"] not in " ".join(command)


def test_whole_run_reaches_the_screen_and_the_store_bill(
    admin: TestClient, launched: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert begin(admin, answers=True, paid_plan=True).status_code == 202
    [(command, given)] = launched
    fake = FakeProviders()
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr("app.rag.embeddings.time.sleep", lambda _seconds: None)
    few = [case for case in CASES if case["id"] in ("pdf_calcario", "pdf_aluguel")]
    monkeypatch.setattr(documents, "load_cases", lambda: few)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(given)))
    assert documents.main(command[3:]) == 0
    data = admin.get(API)
    shown = data.json()
    assert shown["state"]["status"] == "done" and shown["state"]["done"] == shown["state"]["total"] == 3
    assert set(shown["result"]["search"]["searches"]) == set(documents.SEARCHES)
    summary = shown["result"]["answers"]["summary"]
    assert summary["graded"] == summary["planned"] == 2 and summary["cost_brl"] > 0
    assert set(fake.hosts()) == {"api.openai.com", "api.groq.com"}
    assert KEYS["openai"] not in data.text and KEYS["groq"] not in data.text
    # O historico dos modelos nao se mistura com este relatorio
    assert admin.get("/api/v1/admin/ai/evals").json()["history"] == []
    with admin.app.state.db_manager.session_factory() as db:  # type: ignore[attr-defined]
        rows = db.query(AIUsageEvent).filter_by(agent=panel.USAGE_AGENT).all()
        assert len(rows) == len(fake.requests)


def test_refused_key_is_told_on_the_screen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeProviders()
    fake.status = 401
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"keys": {"openai": KEYS["openai"]}})))
    args = ["--painel", "--sim", "--saida", str(tmp_path), "--leitor", "openai:text-embedding-3-small"]
    assert documents.main(args) == 1
    state = progress.read_state(tmp_path)
    assert state and state["status"] == "failed" and state["message"] and KEYS["openai"] not in state["message"]
    assert not list(tmp_path.glob("pdfs-*"))
