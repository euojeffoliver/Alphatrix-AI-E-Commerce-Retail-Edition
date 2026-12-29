"""Medidor de IA e pesquisa de produto na internet."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.agents import knowledge_gap
from app.database.models import AIUsageEvent, WebSearchLog
from app.services import ai_usage_service as usage
from app.services import web_search_service as web
from app.services.panel_settings_service import set_panel_setting
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/ai"


@pytest.fixture(autouse=True)
def empty_queue():
    usage._pending.clear()
    yield
    usage._pending.clear()


def google_answer(text: str, *, sources: int = 1) -> SimpleNamespace:
    chunks = [
        SimpleNamespace(web=SimpleNamespace(uri=f"https://fabricante.test/{i}", title="Fabricante"))
        for i in range(sources)
    ]
    metadata = SimpleNamespace(
        grounding_chunks=chunks, search_entry_point=SimpleNamespace(rendered_content="<b>busca</b>")
    )
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(grounding_metadata=metadata)],
        usage_metadata=SimpleNamespace(
            prompt_token_count=100, candidates_token_count=50, thoughts_token_count=10
        ),
    )


class FakeGoogle:
    def __init__(self, answer: SimpleNamespace) -> None:
        self.answer = answer
        self.questions: list[str] = []
        self.models = self

    def generate_content(self, *, model: str, contents: list[str], config: object) -> SimpleNamespace:
        self.questions.append(contents[0])
        return self.answer


def test_usage_shows_cost_by_agent_without_the_conversation(store: Store) -> None:  # noqa: F811
    with usage.usage_scope(agent="sales", conversation_id="5511999998888"):
        usage.record_usage(
            model="models/gemini-3.5-flash-lite",
            input_tokens=1_000_000,
            output_tokens=100_000,
            started=time.perf_counter(),
        )
    usage.record_usage(model="modelo-novo", input_tokens=10, started=time.perf_counter())
    login_admin_with_2fa(store.client)
    data = store.client.get(URL).json()["usage"]
    # (1M x 0,30 + 0,1M x 2,50) x 5,50
    assert data["month_brl"] == data["today_brl"] == pytest.approx(3.025)
    assert data["calls"] == 2 and data["calls_without_price"] == 1
    assert data["conversations"] == 1
    assert {row["name"] for row in data["by_agent"]} == {"sales", "outros"}
    with store.db() as db:
        saved = db.scalars(select(AIUsageEvent)).all()
        assert all("5511" not in (event.conversation_hash or "") for event in saved)


def test_monthly_limit_warns_once_per_level(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    body = {
        "prices": {"m": {"input": 1, "output": 0}},
        "usd_brl": 1,
        "monthly_limit_brl": 1,
    }
    assert store.client.put(f"{URL}/usage-settings", json=body).status_code == 200
    warned = []
    for _ in range(3):
        usage.record_usage(model="m", input_tokens=500_000, started=time.perf_counter())
        with store.db() as db:
            usage.flush_usage(db)
            warned.append(usage.warn_if_near_limit(db, store.settings))
    assert warned == [False, True, False]


def test_web_search_turned_on_without_a_real_test_stays_off(store: Store) -> None:  # noqa: F811
    """Loja que ligou antes de existir o teste: aparece desligada ate passar nele."""
    turn_on(store, tested=False)
    login_admin_with_2fa(store.client)
    search = store.client.get(URL).json()["models"]["web_search"]
    assert search["enabled"] is False and search["waiting_test"] is True
    google = FakeGoogle(google_answer("A cafeteira é de alumínio."))
    assert ask(store, google, "A cafeteira é de alumínio?").outcome == "disabled"


def test_search_test_explains_the_free_plan(store: Store) -> None:  # noqa: F811
    class NoQuota:
        def __init__(self) -> None:
            self.models = self

        def generate_content(self, **_kwargs: object) -> None:
            raise RuntimeError("429 RESOURCE_EXHAUSTED: limit: 0")

    assert "plano gratuito" in web.try_search(store.settings, client=NoQuota())
    good = FakeGoogle(google_answer("Tem 210 por 297 milímetros."))
    assert web.try_search(store.settings, client=good) is None
    no_source = FakeGoogle(google_answer("Tem 210 por 297 milímetros.", sources=0))
    assert "fontes" in web.try_search(store.settings, client=no_source)


def turn_on(store: Store, **values: object) -> None:  # noqa: F811
    with store.db() as db:
        set_panel_setting(db, web.SETTING_KEY, {"enabled": True, "tested": True, **values})
        db.commit()


def ask(store: Store, client: FakeGoogle, question: str) -> web.WebAnswer:  # noqa: F811
    with store.db() as db:
        return web.search_product(db, store.settings, question=question, client=client)


def test_search_answers_with_sources_and_hides_personal_data(store: Store) -> None:  # noqa: F811
    google = FakeGoogle(google_answer("A cafeteira é de alumínio."))
    assert ask(store, google, "A cafeteira é de alumínio?").outcome == "disabled"
    turn_on(store)
    answer = ask(store, google, "Cafeteira Italiana é de alumínio? me chama no 11 99999-8888 a@b.com")
    assert answer.outcome == "answered" and answer.sources[0]["url"].startswith("https://")
    assert "99999" not in google.questions[0] and "a@b.com" not in google.questions[0]


@pytest.mark.parametrize(
    "answer",
    [
        google_answer("Sem fonte nenhuma.", sources=0),
        google_answer("Custa R$ 50,00."),
        google_answer("Tem garantia de um ano."),
        google_answer("NAO_ENCONTREI"),
    ],
)
def test_unsafe_answers_are_discarded(store: Store, answer: SimpleNamespace) -> None:  # noqa: F811
    turn_on(store)
    assert ask(store, FakeGoogle(answer), "A cafeteira é de alumínio?").outcome == "no_reliable_answer"


def test_store_topics_and_daily_limit_do_not_reach_google(store: Store) -> None:  # noqa: F811
    google = FakeGoogle(google_answer("A cafeteira é de alumínio."))
    turn_on(store, daily_limit=1)
    assert ask(store, google, "Qual o preço da cafeteira?").outcome == "blocked_topic"
    assert google.questions == []
    assert ask(store, google, "A cafeteira é de alumínio?").outcome == "answered"
    assert ask(store, google, "Serve em fogão de indução?").outcome == "daily_limit"
    assert len(google.questions) == 1
    with store.db() as db:
        assert len(db.scalars(select(WebSearchLog)).all()) == 2


@pytest.mark.parametrize(
    ("channel", "message", "searched"),
    [
        ("web_whatsapp_sim", "a cafeteira é de alumínio?", True),
        ("whatsapp_wuzapi", "a cafeteira é de alumínio?", False),
        ("web_whatsapp_sim", "a cafeteira tem garantia?", False),
    ],
)
def test_gap_searches_only_on_the_site_or_calls_a_person(
    monkeypatch, channel: str, message: str, searched: bool
) -> None:
    monkeypatch.setattr(
        knowledge_gap,
        "search_product",
        lambda *_a, **_k: web.WebAnswer("answered", "É de alumínio.", [{"title": "F", "url": "https://f"}]),
    )
    runtime = SimpleNamespace(tool_ctx=SimpleNamespace(settings=object(), db=None))
    result = knowledge_gap.resolve_knowledge_gap(
        {"final_response": "SEM_INFORMACAO: cafeteira, material"},
        state={"channel": channel, "current_message": message},
        runtime=runtime,
    )
    if searched:
        assert result["final_response"] == "É de alumínio."
        assert result["extracted_entities"]["ui_widget"] == "web_sources"
    else:
        assert result["requires_human_handoff"] is True
        assert "atendente" in result["handoff_message"]
