"""OpenRouter (so modelos gratuitos) e Mistral, do painel ate a resposta. A rede e simulada."""

from __future__ import annotations

from typing import Any

import httpx
import httpx2
from pydantic import SecretStr
import pytest

from app.agents.ai_security import sanitize_ai_output
from app.agents.base import _extract_ai_text
from app.evals import improve, run
from app.evals.store import AI_HOSTS, EvalStore
from app.exceptions import AlphatrixBaseError, ConfigurationError, DomainValidationError, ExternalServiceError
from app.logging_config import redact_sensitive_text
from app.services import ai_models_service as models
from app.services import ai_usage_service as usage
from app.services import llm_factory
from tests.test_ai_models import KEYS, URL, FakeProviders, connect, fake, shop, switch, try_model  # noqa: F401
from tests.test_cart_survives_payment import Store, store  # noqa: F401

FREE = "google/gemma-4-31b-it:free"
HOSTS = {"openrouter": "openrouter.ai", "mistral": "api.mistral.ai"}


@pytest.mark.parametrize(
    ("provider", "model"), [(name, model) for name in HOSTS for model in models.CHAT_MODELS[name]]
)
def test_model_works_from_the_panel_to_the_answer(
    shop: Store, fake: FakeProviders, provider: str, model: str  # noqa: F811
) -> None:
    connect(shop, provider)
    result = try_model(shop, provider, model)
    assert result["passed"] is True, result
    assert any("foto" in step["label"] for step in result["steps"]) is llm_factory.reads_photos(provider, model)
    assert switch(shop, "sales", provider, model).status_code == 200

    fake.requests.clear()
    answer = llm_factory.get_chat_model(shop.settings, agent="sales").invoke("oi")
    host, body = fake.requests[-1]
    assert host == HOSTS[provider] and body["model"] == model
    assert "rascunho interno" not in _extract_ai_text(answer.content)


def test_customer_talk_never_goes_to_a_company_that_keeps_it(shop: Store, fake: FakeProviders) -> None:  # noqa: F811
    connect(shop, "openrouter")
    llm_factory.get_chat_model(shop.settings, choice=("openrouter", FREE)).invoke("oi")
    assert fake.requests[-1][1]["provider"] == {"data_collection": "deny"}

    keys = {"openrouter": SecretStr(KEYS["openrouter"])}
    for invented, expected in ((True, "allow"), (False, "deny")):
        evals = EvalStore(keys, invented_data=invented)
        try:
            settings = evals.settings(shop.settings.data_dir / "x.db", ("openrouter", FREE))
            llm_factory.get_chat_model(settings).invoke("oi")
        finally:
            evals.close()
        assert fake.requests[-1][1]["provider"] == {"data_collection": expected}


def test_improvement_with_a_real_conversation_is_not_invented_data(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(improve, "EvalStore", lambda *_args, **kwargs: seen.update(kwargs))
    given = {"choice": ["openrouter", FREE], "agent_models": {}, "paid": True, "keys": {}, "skills": []}
    exam = improve.Exam(given, None)  # type: ignore[arg-type]
    exam.store({})
    assert seen["invented_data"] is False
    # Ter creditos aumenta o limite do dia, nao o do minuto
    assert exam.pace is not None and exam.pace.calls == 20


def test_mistral_receives_the_field_it_knows(shop: Store, fake: FakeProviders) -> None:  # noqa: F811
    connect(shop, "mistral")
    for model, effort in (("mistral-large-4", "low"), ("mistral-5-nano", None)):
        llm_factory.get_chat_model(shop.settings, choice=("mistral", model)).invoke("oi")
        body = fake.requests[-1][1]
        assert body["max_tokens"] >= 2048 and "max_completion_tokens" not in body
        assert body.get("reasoning_effort") == effort


@pytest.mark.parametrize("provider", list(HOSTS))
def test_only_conversation_and_errors_name_the_right_company(
    shop: Store, fake: FakeProviders, provider: str  # noqa: F811
) -> None:
    connect(shop, provider)
    item = next(p for p in shop.client.get(URL).json()["models"]["providers"] if p["id"] == provider)
    assert item["image_models"] == [] and not any(item["function_models"].values())
    label = llm_factory.PROVIDER_LABELS[provider]
    fake.status = 402
    detail = try_model(shop, provider, models.CHAT_MODELS[provider][0])["steps"][0]["detail"]
    assert label in detail and "sem saldo" in detail and "OpenAI" not in detail
    assert usage.provider_of(models.CHAT_MODELS[provider][0]) == label
    assert KEYS[provider] not in redact_sensitive_text(f"falhou com {KEYS[provider]}")
    assert KEYS[provider] not in sanitize_ai_output(f"a chave é {KEYS[provider]}", shop.settings)


def test_free_model_costs_nothing_and_the_name_must_say_free() -> None:
    assert models.clean_choice("chat", "openrouter", FREE) == ("openrouter", FREE)
    assert usage.estimate_cost_brl(FREE, 1_000_000, 1_000_000, usage.DEFAULTS) == 0
    for bad in ("openai/gpt-6-luna", "https://outro.site/v1:free", "a/b/c-modelo:free", "gemma-4-31b-it:free"):
        with pytest.raises(DomainValidationError, match=":free"):
            models.clean_choice("chat", "openrouter", bad)
    for bad in ("zai-glm-5-3", "https://outro.site", "mistral-5/nano"):
        with pytest.raises(DomainValidationError):
            models.clean_choice("chat", "mistral", bad)
    assert all(usage.price_of(m, usage.DEFAULT_PRICES) for m in models.CHAT_MODELS["mistral"])


def test_key_check_does_not_trust_the_public_model_list(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    def answer(url: str, **_kwargs: Any) -> httpx.Response:
        asked.append(url)
        return httpx.Response(200 if url.endswith("/models") else 401)

    monkeypatch.setattr(models.httpx, "get", answer)
    with pytest.raises(DomainValidationError, match="recusada"):
        models.check_key("openrouter", KEYS["openrouter"])
    models.check_key("mistral", KEYS["mistral"])
    assert asked == ["https://openrouter.ai/api/v1/key", "https://api.mistral.ai/v1/models"]


def _refusal(shop: Store, monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any]) -> AlphatrixBaseError:  # noqa: F811
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda _t, _r: httpx2.Response(status, json=body))
    with pytest.raises(Exception) as caught:
        llm_factory.get_chat_model(shop.settings, choice=("openrouter", FREE)).invoke("oi")
    return llm_factory.classify_gemini_error(caught.value, context="testar", model_name=FREE)


def test_openrouter_refusals_are_explained(shop: Store, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    connect(shop, "openrouter")
    policy = {"error": {"message": "No endpoints found matching your data policy", "code": 404}}
    error = _refusal(shop, monkeypatch, 404, policy)
    assert isinstance(error, ConfigurationError) and "guardar as conversas" in error.message
    # A falha da empresa por tras do modelo pode vir dentro de uma resposta 200
    error = _refusal(shop, monkeypatch, 200, {"error": {"message": "Provider returned error", "code": 429}})
    assert isinstance(error, ExternalServiceError) and "OpenRouter" in error.message
    assert error.details["ai_provider"] == "openrouter"


def test_evals_know_the_free_limits_of_each_company() -> None:
    assert set(HOSTS.values()) <= AI_HOSTS
    turns = sum(len(case["turns"]) for case in run.quick_cases())
    quick = run.forecast(("openrouter", FREE), turns, run.FACTORY_PRICES, paid=False)
    assert quick["cost_brl"] == 0 and quick["over_free_day"] is (turns * run.CALLS_PER_TURN > 50)
    everything = sum(len(case["turns"]) for case in run.load_cases())
    full = {paid: run.forecast(("openrouter", FREE), everything, run.FACTORY_PRICES, paid=paid) for paid in (False, True)}
    assert full[False]["over_free_day"] is True and full[True]["over_free_day"] is False
    assert run.minute_limit("groq", paid=True) is None and run.minute_limit("mistral", paid=False) is None
    print("rápida:", turns * run.CALLS_PER_TURN, "completa:", everything * run.CALLS_PER_TURN)
