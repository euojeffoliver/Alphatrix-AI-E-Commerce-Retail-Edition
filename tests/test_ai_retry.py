"""Quando o Google cai por um instante, a loja tenta de novo antes de incomodar quem esta usando."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from google.genai import errors
import pytest

from app.services import ai_usage_service
from app.services.llm_factory import classify_gemini_error


def _down(code: int = 503) -> errors.APIError:
    return errors.ServerError(code, {"error": {"code": code, "status": "UNAVAILABLE", "message": "overloaded"}})


def _client(*answers: Any) -> tuple[Any, list[Any]]:
    queue, calls = list(answers), []

    def generate_content(**request: Any) -> Any:
        calls.append(request)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)), calls


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ai_usage_service.clock, "sleep", lambda _seconds: None)


def _ask(client: Any, **extra: Any) -> Any:
    return ai_usage_service.metered_generate(client, agent="audio", model="m", contents=["oi"], **extra)


def test_short_outage_is_retried() -> None:
    answer = SimpleNamespace(text="Whey Protein", usage_metadata=None)
    client, calls = _client(_down(), _down(500), answer)
    assert _ask(client) is answer
    assert len(calls) == 3


def test_long_outage_explains_itself_without_blaming_the_key() -> None:
    client, calls = _client(_down(), _down(), _down())
    with pytest.raises(errors.ServerError) as failure:
        _ask(client)
    assert len(calls) == 3
    message = classify_gemini_error(failure.value, context="transcrever o áudio").message
    assert "fora do ar" in message and "Não é problema da sua chave" in message
    assert "503" not in message


def test_other_errors_and_images_are_not_repeated() -> None:
    refused = errors.ClientError(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "x"}})
    client, calls = _client(refused)
    with pytest.raises(errors.ClientError):
        _ask(client)
    assert len(calls) == 1
    client, calls = _client(_down())
    with pytest.raises(errors.ServerError):
        _ask(client, retry=False)
    assert len(calls) == 1
