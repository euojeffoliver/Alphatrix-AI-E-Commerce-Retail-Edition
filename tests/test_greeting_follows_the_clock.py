"""O cumprimento segue a hora de Brasilia, e nao o que o cliente escreveu."""

from __future__ import annotations

from datetime import datetime, timezone

from langchain_core.messages import AIMessage, BaseMessage
import pytest

from app import timezone_utils
from app.timezone_utils import BRASILIA_TZ, correct_greeting, current_greeting, format_brasilia_clock_context
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import _chat


class Parrot:
    """O pior caso: a IA ignora a instrucao e repete o cumprimento do cliente."""

    def __init__(self, greeting: str) -> None:
        self.greeting, self.seen = greeting, ""

    def bind_tools(self, *_args: object, **_kwargs: object) -> "Parrot":
        return self

    def invoke(self, messages: list[BaseMessage], *_args: object, **_kwargs: object) -> AIMessage:
        self.seen += "".join(str(message.content) for message in messages)
        return AIMessage(content=f"{self.greeting}! Como posso ajudar?")


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 26, hour, minute, tzinfo=BRASILIA_TZ)


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (4, 59, "boa noite"), (5, 0, "bom dia"), (11, 59, "bom dia"), (12, 0, "boa tarde"),
        (17, 59, "boa tarde"), (18, 0, "boa noite"), (22, 0, "boa noite"), (0, 0, "boa noite"),
    ],
)
def test_each_part_of_the_day(hour: int, minute: int, expected: str) -> None:
    now = _at(hour, minute)
    assert current_greeting(now) == expected
    # Servidor em UTC, como na hospedagem: o resultado e o mesmo
    assert current_greeting(now.astimezone(timezone.utc)) == expected
    assert f"Cumprimento certo para esta hora: {expected}." in format_brasilia_clock_context(now)


@pytest.mark.parametrize("message", ["bom dia", "Boa tarde!", "boa noite"])
@pytest.mark.parametrize(("hour", "expected"), [(9, "Bom dia!"), (15, "Boa tarde!"), (22, "Boa noite!")])
def test_the_chat_answers_with_the_right_one(
    store: Store, monkeypatch: pytest.MonkeyPatch, message: str, hour: int, expected: str  # noqa: F811
) -> None:
    monkeypatch.setattr(timezone_utils, "now_brasilia", lambda: _at(hour))
    parrot = Parrot(message.strip("!").capitalize())
    monkeypatch.setattr(store.client.app.state.chat_service, "_resolve_llm", lambda: parrot)
    reply = _chat(store, message, f"site-{hour}", channel="web")
    assert reply.intent == "casual_greeting" and reply.response == f"{expected} Como posso ajudar?"
    # A IA recebeu a hora certa e o cumprimento certo
    assert f"Cumprimento certo para esta hora: {expected[:-1].lower()}" in parrot.seen


def test_an_ai_that_repeats_the_customer_is_corrected() -> None:
    night = _at(22)
    for text, expected in (
        ("Bom dia! Como posso ajudar?", "Boa noite! Como posso ajudar?"),
        ("Olá, Ana! Bom dia, tudo bem?", "Olá, Ana! Boa noite, tudo bem?"),
        ("Oi, bom dia!", "Oi, boa noite!"),
        ("Bom dia Ana, temos sim.", "Boa noite Ana, temos sim."),
        # Fora da abertura e em nome de produto, o texto fica como esta
        ("Temos a caneca Bom Dia por R$ 29,90.", "Temos a caneca Bom Dia por R$ 29,90."),
        ("Abrimos amanhã às 09:00.", "Abrimos amanhã às 09:00."),
    ):
        assert correct_greeting(text, night) == expected
