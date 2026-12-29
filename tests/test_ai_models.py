"""Chaves e modelos de IA pelo painel. OpenAI e Anthropic simuladas na rede, com os SDKs de verdade."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx2
from langchain_core.outputs import ChatResult
from langchain_core.embeddings import FakeEmbeddings
from langchain_core.documents import Document as Chunk
import pytest
from sqlalchemy import select

from app.agents.ai_security import sanitize_ai_output
from app.agents.chat_service import ChannelEnvelope
from app.core.ai.image_generation import build_image_generator_provider
from app.core.ai.openai_images import OpenAIImageProvider
from app.database.models import AIUsageEvent, AppSetting, AuditLog, HumanHandoff
from app.exceptions import DomainValidationError
from app.logging_config import redact_sensitive_text
from app.services import ai_usage_service as usage
from app.services import ai_models_service as models
from app.services import web_search_service as web
from app.services import llm_factory
from app.services.ai_functions import search_web
from app.services.ai_model_test_service import solid_png
from app.services.store_maintenance import run_store_maintenance
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_admin_orders import fresh_code
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/ai"
KEYS = {
    "google": "AIzaTesteDeChaveFalsa1234567890",
    "openai": "sk-proj-chave-falsa-de-teste-1234",
    "anthropic": "sk-ant-chave-falsa-de-teste-5678",
    "groq": "gsk_chavefalsadetestedogroq9012",
    "openrouter": "sk-or-v1-chavefalsadeteste3456",
    # A Mistral nao usa prefixo nas chaves
    "mistral": "ChaveFalsaDeTesteDaMistral7890",
}


class FakeProviders:
    """Responde como a OpenAI e a Anthropic e guarda o que recebeu."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.status = 200
        self.ignore_tools = False

    def hosts(self) -> list[str]:
        return [host for host, _body in self.requests]

    def handle(self, _transport: object, request: httpx2.Request) -> httpx2.Response:
        host = request.url.host
        is_json = "json" in request.headers.get("content-type", "")
        body = json.loads(request.read()) if is_json else {"multipart": True}
        self.requests.append((host, body))
        if self.status != 200:
            error = {"error": {"type": "error", "message": f"falha simulada {KEYS['openai']}"}}
            return httpx2.Response(self.status, json=error, headers={"x-should-retry": "false"})
        if "/images/" in request.url.path:
            image = base64.b64encode(solid_png((1, 2, 3), 8)).decode()
            totals = {"input_tokens": 100, "output_tokens": 1000, "total_tokens": 1100}
            return httpx2.Response(200, json={"created": 1, "data": [{"b64_json": image}], "usage": totals})
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx2.Response(200, json={"text": ""})
        if request.url.path.endswith("/embeddings"):
            texts = body["input"]
            vectors = [[1.0, 0.1] if "ulfite" in t or "folhas" in t else [0.0, 1.0] for t in texts]
            data = [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]
            totals = {"prompt_tokens": 1, "total_tokens": 1}
            return httpx2.Response(
                200, json={"object": "list", "model": body["model"], "data": data, "usage": totals}
            )
        if "web_search" in json.dumps(body.get("tools") or []):
            return httpx2.Response(200, json=self.searched(host, body["model"]))
        text, tool = self.answer(json.dumps(body, ensure_ascii=False), body.get("tools"))
        if host == "api.anthropic.com":
            content = (
                [{"type": "tool_use", "id": "t1", "name": tool, "input": {"produto": "garrafa"}}]
                if tool
                else [{"type": "text", "text": text}]
            )
            thinking = {"type": "thinking", "thinking": "", "signature": "assinado"}
            return httpx2.Response(
                200,
                json={
                    "id": "m", "type": "message", "role": "assistant", "model": body["model"],
                    "content": [thinking, *content], "stop_reason": "end_turn", "stop_sequence": None,
                    "usage": {"input_tokens": 1000, "output_tokens": 100},
                },
            )
        if host in ("api.groq.com", "openrouter.ai", "api.mistral.ai"):
            if host == "api.mistral.ai" and not tool:
                # Os modelos que raciocinam respondem em pedacos
                thought = {"type": "thinking", "thinking": [{"type": "text", "text": "rascunho interno"}]}
                text = [thought, {"type": "text", "text": text}]
            call = {"id": "c1", "type": "function", "function": {"name": tool, "arguments": '{"produto": "garrafa"}'}}
            message = {"role": "assistant", "content": None if tool else text, "tool_calls": [call] if tool else None}
            return httpx2.Response(
                200,
                json={
                    "id": "g", "object": "chat.completion", "created": 1, "model": body["model"],
                    "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100},
                },
            )
        output: dict[str, Any] = (
            {
                "type": "function_call", "id": "fc_1", "call_id": "c1", "name": tool,
                "arguments": '{"produto": "garrafa"}', "status": "completed",
            }
            if tool
            else {
                "type": "message", "id": "msg_1", "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "cifrado"}
        return httpx2.Response(
            200,
            json={
                "id": "r", "object": "response", "created_at": 1, "status": "completed",
                "model": body["model"], "output": [reasoning, output], "parallel_tool_calls": True,
                "tool_choice": "auto", "tools": [],
                "usage": {
                    "input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 20},
                },
            },
        )

    @staticmethod
    def searched(host: str, model: str) -> dict[str, Any]:
        """Formato das respostas com fonte, como na documentacao de cada empresa."""
        page = {"url": "https://norma.test/a4", "title": "Norma"}
        if host == "api.anthropic.com":
            result = {"type": "web_search_result", "encrypted_content": "x", "page_age": None, **page}
            cited = {"type": "web_search_result_location", "encrypted_index": "x", "cited_text": "210", **page}
            return {
                "id": "m", "type": "message", "role": "assistant", "model": model,
                "content": [
                    {"type": "text", "text": "Vou pesquisar."},
                    {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "a4"}},
                    {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [result]},
                    {"type": "text", "text": "Tem 210 por 297 milímetros.", "citations": [cited]},
                ],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        text = "Tem 210 por 297 milímetros. ([norma.test](https://norma.test/a4))"
        note = {"type": "url_citation", "start_index": 28, "end_index": len(text), **page}
        return {
            "id": "r", "object": "response", "created_at": 1, "status": "completed", "model": model,
            "parallel_tool_calls": True, "tool_choice": "required", "tools": [],
            "output": [
                {"type": "web_search_call", "id": "ws", "status": "completed", "action": {"type": "search", "query": "a4"}},
                {
                    "type": "message", "id": "msg", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": text, "annotations": [note]}],
                },
            ],
            "usage": {
                "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0},
            },
        }

    def answer(self, sent: str, tools: Any) -> tuple[str, str | None]:
        if "consultar_estoque" in sent and tools:
            done = any(mark in sent for mark in ("tool_result", "function_call_output", "tool_call_id"))
            return "Temos 17 garrafas.", None if done or self.ignore_tools else "consultar_estoque"
        if "cor desta imagem" in sent:
            return "É vermelha.", None
        if "Orchestrator Agent" in sent:
            return '{"intent": "product_search", "assigned_agent": "sales", "confidence": 0.9}', None
        return "Você pode vir até as 18h.", None


@pytest.fixture(autouse=True)
def empty_queue():
    usage._pending.clear()
    yield
    usage._pending.clear()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProviders:
    providers = FakeProviders()
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: providers.handle(t, r))
    return providers


@pytest.fixture
def shop(store: Store, fake: FakeProviders) -> Store:  # noqa: F811
    login_admin_with_2fa(store.client)
    store.client.app.state.ai_key_checker = lambda _provider, _key: None
    return store


def connect(shop: Store, provider: str) -> dict[str, Any]:
    body = {"api_key": KEYS[provider], "code": fresh_code(shop)}
    response = shop.client.put(f"{URL}/keys/{provider}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def try_model(shop: Store, provider: str, model: str, use: str = "chat") -> dict[str, Any]:
    response = shop.client.post(
        f"{URL}/models/test", json={"use": use, "provider": provider, "model": model}
    )
    assert response.status_code == 200, response.text
    return response.json()


def switch(shop: Store, slot: str, provider: str | None, model: str = "", **extra: Any) -> Any:
    body = {
        "choice": {"provider": provider, "model": model} if provider else None,
        "notice_version": models.NOTICE_VERSION,
        "code": fresh_code(shop),
        **extra,
    }
    return shop.client.put(f"{URL}/models/{slot}", json=body)


def use(shop: Store, slot: str, provider: str, model: str) -> dict[str, Any]:
    connect(shop, provider)
    assert try_model(shop, provider, model)["passed"] is True
    response = switch(shop, slot, provider, model)
    assert response.status_code == 200, response.text
    return response.json()


def test_every_route_needs_an_admin(store: Store) -> None:  # noqa: F811
    code = {"code": "123456"}
    choice = {"provider": "openai", "model": "gpt-6-luna"}
    calls: list[tuple[str, str, dict[str, Any]]] = [
        ("PUT", "/keys/openai", {**code, "api_key": KEYS["openai"]}),
        ("POST", "/keys/openai/remove", code),
        ("POST", "/models/test", {**choice, "use": "chat"}),
        ("PUT", "/models/chat", {**code, "choice": choice}),
        ("POST", "/models/chat/previous", code),
    ]

    def statuses() -> set[int]:
        return {store.client.request(m, URL + path, json=body).status_code for m, path, body in calls}

    # A loja de teste ja comeca com um cliente logado
    assert statuses() == {403}
    store.client.cookies.clear()
    assert statuses() == {401}


def test_wrong_code_changes_nothing(shop: Store) -> None:
    tested: list[str] = []
    shop.client.app.state.ai_key_checker = lambda _provider, key: tested.append(key)
    wrong = shop.client.put(
        f"{URL}/keys/openai", json={"api_key": KEYS["openai"], "code": "000000"}
    )
    assert wrong.status_code == 401 and tested == []
    connect(shop, "openai")
    try_model(shop, "openai", "gpt-6-luna")
    assert switch(shop, "chat", "openai", "gpt-6-luna", code="000000").status_code == 401
    assert llm_factory.chat_choice(shop.settings)[0] == "google"


@pytest.mark.parametrize("provider", ["google", "openai", "anthropic"])
def test_key_is_encrypted_and_never_returned(shop: Store, provider: str) -> None:
    saved = json.dumps(connect(shop, provider), ensure_ascii=False)
    key = KEYS[provider]
    assert key not in saved and f"••••{key[-4:]}" in saved
    assert key not in shop.client.get(URL).text
    with shop.db() as db:
        assert key not in db.get(AppSetting, models.KEY_SETTINGS[provider]).secret_enc
        log = db.scalar(select(AuditLog).where(AuditLog.action == "ai.key_saved"))
        assert key not in str(log.after_json) and log.after_json["masked"] == f"••••{key[-4:]}"
    assert key not in sanitize_ai_output(f"minha chave é {key}", shop.settings)
    assert key not in redact_sensitive_text(f"erro com {key}")


def test_refused_key_keeps_the_old_one(shop: Store) -> None:
    before = shop.settings.google_api_key

    def refuse(_provider: str, _key: str) -> None:
        raise DomainValidationError("recusada")

    shop.client.app.state.ai_key_checker = refuse
    body = {"api_key": KEYS["google"], "code": fresh_code(shop)}
    assert shop.client.put(f"{URL}/keys/google", json=body).status_code == 422
    assert shop.settings.google_api_key == before


@pytest.mark.parametrize(
    ("provider", "model"), [("openai", "gpt-6-luna"), ("anthropic", "claude-haiku-5-5")]
)
def test_switch_needs_key_notice_and_a_passed_test(
    shop: Store, fake: FakeProviders, provider: str, model: str
) -> None:
    assert "chave" in switch(shop, "chat", provider, model).json()["error"]["message"]
    connect(shop, provider)
    no_notice = switch(shop, "chat", provider, model, notice_version=None)
    assert no_notice.status_code == 422 and "aviso" in no_notice.json()["error"]["message"]
    assert "Teste" in switch(shop, "chat", provider, model).json()["error"]["message"]

    fake.ignore_tools = True
    failed = try_model(shop, provider, model)
    assert [step["ok"] for step in failed["steps"]] == [True, False, True]
    assert switch(shop, "chat", provider, model).status_code == 422
    assert llm_factory.chat_choice(shop.settings)[0] == "google"

    fake.ignore_tools = False
    passed = try_model(shop, provider, model)
    # 4 chamadas de 1.000 tokens de entrada e 100 de saida
    assert passed["passed"] is True and passed["cost_brl"] == pytest.approx(0.0033)
    done = switch(shop, "chat", provider, model)
    assert done.status_code == 200 and done.json()["chat"] == {"provider": provider, "model": model}
    with shop.db() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "ai.model_changed"))
        assert log.before_json["choice"]["provider"] == "google"


def test_new_key_cancels_the_old_test(shop: Store) -> None:
    connect(shop, "openai")
    try_model(shop, "openai", "gpt-6-luna")
    body = {"api_key": "sk-outra-chave-falsa-de-teste-9999", "code": fresh_code(shop)}
    assert shop.client.put(f"{URL}/keys/openai", json=body).status_code == 200
    assert switch(shop, "chat", "openai", "gpt-6-luna").status_code == 422


def test_refused_request_stops_the_test_without_leaking_the_key(
    shop: Store, fake: FakeProviders
) -> None:
    connect(shop, "openai")
    fake.status = 401
    result = try_model(shop, "openai", "gpt-6-luna")
    assert [step["ok"] for step in result["steps"]] == [False, None, None]
    assert "recusou a chave" in result["steps"][0]["detail"]
    assert KEYS["openai"] not in json.dumps(result)
    assert len(fake.requests) == 1


def test_each_agent_can_use_its_own_model(
    shop: Store, fake: FakeProviders, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_google(*_args: Any, **_kwargs: Any) -> ChatResult:
        raise AssertionError("o Google nao pode receber a conversa")

    use(shop, "chat", "openai", "gpt-6-luna")
    use(shop, "sales", "anthropic", "claude-sonnet-5-6")
    monkeypatch.setattr(llm_factory.MeteredChatModel, "_generate", no_google)
    service = shop.client.app.state.chat_service
    monkeypatch.setattr(service, "_use_configured_llm", True)
    monkeypatch.setattr(service, "_injected_llm", None)
    fake.requests.clear()
    usage._pending.clear()

    reply = shop.client.post("/api/v1/chat/message", json={"message": "quero comprar uma cafeteira"})
    assert reply.status_code == 200, reply.text
    assert reply.json()["assigned_agent"] == "sales"
    assert set(fake.hosts()) == {"api.openai.com", "api.anthropic.com"}
    used = {(event["agent"], event["model"]) for event in usage._pending}
    assert used == {
        ("orchestrator", "gpt-6-luna"),
        ("sales", "claude-sonnet-5-6"),
        ("conferente", "gpt-6-luna"),
    }
    for host, body in fake.requests:
        assert "temperature" not in body and "top_p" not in body
        if host == "api.openai.com":
            assert body["store"] is False

    totals = {row["name"]: row["calls"] for row in shop.client.get(URL).json()["usage"]["by_provider"]}
    assert set(totals) == {"OpenAI", "Anthropic"}

    general = switch(shop, "sales", None)
    assert general.status_code == 200 and general.json()["agents"]["sales"] is None
    assert llm_factory.chat_choice(shop.settings, "sales") == ("openai", "gpt-6-luna")


def test_going_back_needs_only_the_code(shop: Store) -> None:
    connect(shop, "google")
    before = llm_factory.chat_choice(shop.settings)
    use(shop, "chat", "openai", "gpt-6-luna")
    wrong = shop.client.post(f"{URL}/models/chat/previous", json={"code": "000000"})
    assert wrong.status_code == 401
    back = shop.client.post(f"{URL}/models/chat/previous", json={"code": fresh_code(shop)})
    assert back.status_code == 200, back.text
    assert llm_factory.chat_choice(shop.settings) == before


def test_choice_survives_a_restart_and_reaches_other_processes(shop: Store) -> None:
    use(shop, "chat", "anthropic", "claude-haiku-5-5")
    other = shop.settings.model_copy(
        update={"ai_chat_provider": "google", "ai_chat_model": None, "anthropic_api_key": None}
    )
    other._env_ai_keys = {}
    with shop.db() as db:
        run_store_maintenance(db, other)
    assert llm_factory.chat_choice(other) == ("anthropic", "claude-haiku-5-5")
    assert llm_factory.provider_key(other, "anthropic") == KEYS["anthropic"]


def test_key_in_use_cannot_be_removed(shop: Store) -> None:
    def remove(provider: str) -> Any:
        return shop.client.post(f"{URL}/keys/{provider}/remove", json={"code": fresh_code(shop)})

    connect(shop, "google")
    assert remove("google").status_code == 422
    use(shop, "chat", "openai", "gpt-6-luna")
    assert "em uso" in remove("openai").json()["error"]["message"]
    shop.client.post(f"{URL}/models/chat/previous", json={"code": fresh_code(shop)})
    assert remove("openai").status_code == 200
    assert shop.settings.openai_api_key is None


@pytest.mark.parametrize("model", ["https://outro.site/v1", "../models", "gpt 6", ""])
def test_model_name_cannot_point_elsewhere(shop: Store, model: str) -> None:
    body = {"use": "chat", "provider": "openai", "model": model}
    assert shop.client.post(f"{URL}/models/test", json=body).status_code == 422


def test_provider_down_calls_a_person_and_never_switches_company(
    shop: Store, fake: FakeProviders, monkeypatch: pytest.MonkeyPatch
) -> None:
    use(shop, "chat", "openai", "gpt-6-luna")
    use(shop, "sales", "anthropic", "claude-haiku-5-5")
    service = shop.client.app.state.chat_service
    monkeypatch.setattr(service, "_use_configured_llm", True)
    monkeypatch.setattr(service, "_injected_llm", None)
    fake.requests.clear()
    fake.status = 401
    envelope = ChannelEnvelope(
        text="quero comprar uma cafeteira", session_id="wuzapi_5511999990000", channel="whatsapp_wuzapi"
    )
    with shop.db() as db:
        reply = service.process_message(db, envelope=envelope)
        assert "atendente" in reply.response and "chave" not in reply.response.lower()
        assert reply.requires_human_handoff and db.get(HumanHandoff, reply.handoff_id).status != "resolved"
        # A equipe assumiu: a IA fica calada ate o chamado ser resolvido
        assert service.process_message(db, envelope=envelope).response == ""
    assert set(fake.hosts()) == {"api.openai.com"}
    # No site nao ha como a equipe responder, entao o erro continua aparecendo
    assert shop.client.post("/api/v1/chat/message", json={"message": "oi"}).status_code == 500


def test_image_model_needs_2fa_test_and_uses_openai(shop: Store, fake: FakeProviders) -> None:
    model = "gpt-image-2.6-flare"
    # A rota antiga trocava o modelo de imagem sem codigo
    old = shop.client.put("/api/v1/admin/integrations/gemini-config", json={"image_model": "x-y-z"})
    assert old.status_code in (404, 405)
    connect(shop, "openai")
    assert switch(shop, "image", "openai", model, enabled=True).status_code == 422
    assert try_model(shop, "openai", model, use="image")["passed"] is True
    assert switch(shop, "image", "openai", model, enabled=True, code="000000").status_code == 401
    done = switch(shop, "image", "openai", model, enabled=True)
    assert done.status_code == 200, done.text
    assert done.json()["image"] == {"provider": "openai", "model": model, "enabled": True}

    provider = build_image_generator_provider(shop.settings)
    assert isinstance(provider, OpenAIImageProvider)
    logo = provider.generate_brand_logo(brand_name="Loja Teste")
    assert logo.image_bytes.startswith(b"\x89PNG") and logo.model_name == model
    assert fake.requests[-1][1]["model"] == model
    with shop.db() as db:
        usage.flush_usage(db)
        event = db.scalar(select(AIUsageEvent).where(AIUsageEvent.model == model))
        assert event.agent == "imagens" and float(event.estimated_cost_brl) == pytest.approx(0.1694)

    off = switch(shop, "image", "openai", model, enabled=False)
    assert off.json()["image"]["enabled"] is False


def test_image_that_was_off_must_be_tested_before_turning_on(shop: Store) -> None:
    connect(shop, "google")
    current = shop.client.get(URL).json()["models"]["image"]
    refused = switch(shop, "image", "google", current["model"], enabled=True)
    assert refused.status_code == 422 and "Teste" in refused.json()["error"]["message"]


def test_custom_prices_keep_working_when_new_models_arrive(shop: Store) -> None:
    body = {"prices": {"gpt-6-luna": {"input": 9, "output": 9}}, "usd_brl": 5, "monthly_limit_brl": 0}
    prices = shop.client.put(f"{URL}/usage-settings", json=body).json()["settings"]["prices"]
    assert prices["gpt-6-luna"] == {"input": 9, "output": 9}
    assert "claude-haiku-5-5" in prices


@pytest.mark.parametrize(
    ("provider", "model"), [("openai", "gpt-6-luna"), ("anthropic", "claude-haiku-5-5")]
)
def test_search_is_on_only_after_a_real_search(shop: Store, provider: str, model: str) -> None:
    connect(shop, provider)
    turn_on = {"enabled": True, "daily_limit": 7}
    assert "aviso" in switch(shop, "search", provider, model, **turn_on).json()["error"]["message"]
    turn_on["search_notice_version"] = web.NOTICE_VERSION
    assert "Teste" in switch(shop, "search", provider, model, **turn_on).json()["error"]["message"]
    assert try_model(shop, provider, model, use="search")["passed"] is True
    assert switch(shop, "search", provider, model, code="000000", **turn_on).status_code == 401
    done = switch(shop, "search", provider, model, **turn_on).json()
    assert done["web_search"]["enabled"] is True and done["web_search"]["daily_limit"] == 7
    assert done["functions"]["search"] == {"provider": provider, "model": model}

    found = search_web(shop.settings, query="folha A4", instruction="Responda curto.")
    assert found.text == "Tem 210 por 297 milímetros."
    assert found.sources == [{"url": "https://norma.test/a4", "title": "Norma"}]

    # Chave nova pode nao ter direito a pesquisar: volta a ficar desligada
    connect(shop, provider)
    assert shop.client.get(URL).json()["models"]["web_search"]["enabled"] is False
    off = switch(shop, "search", provider, model, enabled=False).json()["web_search"]
    assert off["enabled"] is False and off["waiting_test"] is False


def test_audio_can_use_openai_but_not_anthropic(shop: Store, fake: FakeProviders) -> None:
    refused = shop.client.post(
        f"{URL}/models/test",
        json={"use": "audio", "provider": "anthropic", "model": "claude-haiku-5-5"},
    )
    assert refused.status_code == 422
    connect(shop, "openai")
    assert try_model(shop, "openai", "gpt-transcribe", use="audio")["passed"] is True
    assert switch(shop, "audio", "openai", "gpt-transcribe").status_code == 200
    fake.requests.clear()
    audio = {"file": ("fala.webm", b"\x1a\x45\xdf\xa3" + b"0" * 300, "audio/webm")}
    url = "/api/v1/admin/website/products/transcribe-description"
    # Sem fala no audio: erro claro, e nada vai para o Google
    assert "entender" in shop.client.post(url, files=audio).json()["error"]["message"]
    assert fake.hosts() == ["api.openai.com"]


def test_new_pdf_model_rereads_everything_before_the_switch(
    shop: Store, fake: FakeProviders
) -> None:
    class Old(FakeEmbeddings):
        size: int = 3

    index = shop.client.app.state.rag_service.vector_store_manager
    index.clear_disk_index()
    index._embeddings = Old(size=3)
    index.add_documents(
        [Chunk(page_content=text, metadata={"document_id": 1}) for text in ("Papel sulfite", "Panela")]
    )
    model = "text-embedding-3-small"
    connect(shop, "openai")
    assert "Teste" in switch(shop, "documents", "openai", model).json()["error"]["message"]
    assert try_model(shop, "openai", model, use="documents")["passed"] is True

    fake.status = 500
    assert switch(shop, "documents", "openai", model).status_code == 200
    failed = shop.client.get(URL).json()["models"]
    assert failed["documents_switch"]["status"] == "failed"
    assert failed["functions"]["documents"]["provider"] == "google"
    assert index.load(force_reload=True).index.d == 3

    fake.status = 200
    assert switch(shop, "documents", "openai", model).status_code == 200
    done = shop.client.get(URL).json()["models"]
    assert done["documents_switch"]["status"] == "done", done["documents_switch"]
    assert done["functions"]["documents"] == {"provider": "openai", "model": model}
    index._store = None
    assert index.load().index.d == 2 and index.get_vector_count() == 2
    best = index.similarity_search_with_score("folhas", k=1)[0][0]
    assert best.page_content == "Papel sulfite" and best.metadata == {"document_id": 1}


@pytest.mark.parametrize("model", models.CHAT_MODELS["groq"])
def test_groq_models_work_from_the_panel_to_the_answer(
    shop: Store, fake: FakeProviders, monkeypatch: pytest.MonkeyPatch, model: str
) -> None:
    connect(shop, "groq")
    result = try_model(shop, "groq", model)
    assert result["passed"] is True
    asked_photo = any("foto" in step["label"] for step in result["steps"])
    assert asked_photo is llm_factory.reads_photos("groq", model)
    assert switch(shop, "sales", "groq", model).status_code == 200

    service = shop.client.app.state.chat_service
    monkeypatch.setattr(service, "_use_configured_llm", True)
    monkeypatch.setattr(service, "_injected_llm", None)
    fake.requests.clear()
    llm_factory.get_chat_model(shop.settings, agent="sales").invoke("oi")
    host, body = fake.requests[-1]
    assert host == "api.groq.com" and body["model"] == model
    # O plano gratuito aceita 8 mil tokens por minuto, somando o espaco reservado para a resposta
    assert body.get("max_tokens", body.get("max_completion_tokens")) <= 2048


def test_text_only_model_cannot_answer_customer_photos(shop: Store) -> None:
    text_only = "openai/gpt-oss-120b"
    connect(shop, "groq")
    assert try_model(shop, "groq", text_only)["passed"] is True
    assert "fotos" in switch(shop, "visao", "groq", text_only).json()["error"]["message"]

    # O modelo geral pode so ler texto: as fotos continuam com quem ja as lia
    before = shop.client.get(URL).json()["models"]["chat"]
    changed = switch(shop, "chat", "groq", text_only)
    assert changed.status_code == 200 and changed.json()["agents"]["visao"] == before
    use(shop, "visao", "openai", "gpt-6-luna")
    # Voltar as fotos para o modelo geral deixaria a loja sem ler fotos
    assert "fotos" in switch(shop, "visao", None).json()["error"]["message"]


def test_groq_only_does_conversation(shop: Store) -> None:
    groq = next(p for p in shop.client.get(URL).json()["models"]["providers"] if p["id"] == "groq")
    assert groq["image_models"] == [] and not any(groq["function_models"].values())
    for slot in ("image", "search", "audio", "documents"):
        with pytest.raises(DomainValidationError):
            models.clean_choice(slot, "groq", "openai/gpt-oss-120b")


def test_groq_error_names_groq_and_hides_the_key(shop: Store, fake: FakeProviders) -> None:
    connect(shop, "groq")
    fake.status = 401
    detail = try_model(shop, "groq", "openai/gpt-oss-20b")["steps"][0]["detail"]
    assert "Groq" in detail and "OpenAI" not in detail
    assert KEYS["groq"] not in redact_sensitive_text(f"falhou com {KEYS['groq']}")
    assert KEYS["groq"] not in sanitize_ai_output(f"a chave é {KEYS['groq']}", shop.settings)
    assert usage.provider_of("openai/gpt-oss-20b") == "Groq"


@pytest.mark.parametrize("model", ["https://outro.site/v1", "../models", "a/b/c-modelo", "/gpt-oss"])
def test_groq_model_name_cannot_be_an_address(model: str) -> None:
    with pytest.raises(DomainValidationError):
        models.clean_choice("chat", "groq", model)
