"""Conferencia por regra em codigo: trocas, recebimento, vagas e textos prontos."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.agents import base
from app.agents.fact_check import drop_sentences, invented_details, keep_told_fields


@pytest.mark.parametrize(
    ("name", "value", "text"),
    [
        ("customer_name", "João Silva", "meu nome é joao silva"),
        ("customer_phone", "(11) 98888-7777", "liga no 11988887777"),
        ("email", "ana@loja.com", "é ana arroba loja ponto com"),
        ("order_number", "ALX-2026-0042", "pedido alx 2026 0042"),
        ("payment_method", "Cartão de Crédito", "passei no crédito"),
        ("payment_method", "Dinheiro", "paguei em espécie"),
        ("item_quantity", "20 caixas", "são vinte caixas"),
        ("scheduled_start", "2026-12-26T10:00:00Z", "amanhã às 10 da manhã"),
        ("scheduled_start", "2026-12-26T15:00:00Z", "dia 26, 3 da tarde"),
        ("scheduled_start", "2026-12-26T12:00:00Z", "amanhã meio dia"),
        ("preferred_schedule", "sábado de manhã", "passo no sábado de manhã"),
        ("stock_or_sales_experience", "2 anos como vendedor em loja", "trabalhei dois anos de vendedor numa loja"),
    ],
)
def test_what_the_client_said_is_kept(name: str, value: str, text: str) -> None:
    assert keep_told_fields({name: value}, text) == {name: value}


@pytest.mark.parametrize(
    ("name", "value", "text"),
    [
        ("customer_name", "João Pereira", "meu nome é João"),
        ("customer_phone", "(11) 98888-7777", "meu número é 11 98888"),
        ("email", "ana@gmail.com", "sou a Ana"),
        ("order_number", "ALX-2026-0042", "não lembro o número do pedido"),
        ("payment_method", "Cartão de Crédito", "passei o cartão"),
        ("payment_method", "PIX", "já paguei"),
        ("item_quantity", "20 caixas", "são umas caixas"),
        ("scheduled_start", "2026-12-26T10:00:00Z", "amanhã de manhã"),
        ("scheduled_start", "2026-12-28T10:00:00Z", "às 10h"),
        ("stock_or_sales_experience", "5 anos em estoque", "trabalhei em estoque"),
        ("defect_observation", "tampa quebrada", "quero trocar"),
        ("customer_name", None, "oi"),
    ],
)
def test_what_nobody_said_is_dropped(name: str, value: str | None, text: str) -> None:
    assert keep_told_fields({name: value}, text) == {}


def test_reply_may_only_repeat_the_facts() -> None:
    facts = ["Troca EXC-2026-AB12 | R$ 1.299,00 | 14h | dia 22/12 | (11) 98888-7777 | /reservas/RES-1"]
    for reply in (
        "Protocolo EXC-2026-AB12, valor R$ 1299,00.", "Pode vir às 2 da tarde.", "Te espero às 14:00 do dia 22.",
        "Vou ligar no 11988887777.", "Faltam só 3 dados para concluir.",
    ):
        assert invented_details(reply, facts) == [], reply
    assert invented_details("Fica pronto em 5 dias.", facts) == ["5"]
    assert invented_details("Custa R$ 9.", facts) == ["9"]
    assert invented_details("Venha às 16h.", facts) == ["16"]
    assert invented_details("Veja em https://outra.com/x.", facts) == ["https://outra.com/x"]
    assert invented_details("Escreva para sac@outra.com", facts) == ["sac@outra.com"]


def test_only_the_wrong_sentence_goes_away() -> None:
    text = "Coloquei no carrinho. O total é R$ 15,00. Quer finalizar?"
    assert drop_sentences(text, ["15,00"]) == "Coloquei no carrinho. Quer finalizar?"
    assert drop_sentences("São 15 unidades.", ["5"]) == "São 15 unidades."


class Says:
    def __init__(self, text: str) -> None:
        self.text = text

    def invoke(self, _messages: list[Any]) -> SimpleNamespace:
        return SimpleNamespace(content=self.text, text=self.text)


def runtime_that_says(text: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(base, "store_clock_context", lambda *_: "")
    ctx = SimpleNamespace(agent_guidance={}, db=None)
    return SimpleNamespace(llm=Says(text), strict_llm=True, tool_ctx=ctx, model_name="teste")


@pytest.mark.parametrize("agent", ["exchange", "receiving_schedule", "recruitment"])
def test_step_agents_fall_back_to_the_system_text(agent: str, monkeypatch: pytest.MonkeyPatch) -> None:
    fact = "Registro #12 confirmado para 10h. Traga a nota fiscal."
    for said, expected in (
        ("Tudo certo, registro #12 às 10h. Traga a nota fiscal!", "Tudo certo, registro #12 às 10h. Traga a nota fiscal!"),
        ("Registro #12 às 10h. Devolvemos o dinheiro em 7 dias.", fact),
    ):
        reply = base.humanize_agent_reply(
            agent_name=agent, role_instruction="Confirme.", state={"messages": [], "current_message": "ok"},
            runtime=runtime_that_says(said, monkeypatch), fallback_reply=fact,
        )
        assert reply == expected


def test_extraction_reads_history_only_when_the_agent_does(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = runtime_that_says(json.dumps({"customer_name": "Ana Lima", "order_number": "A-77"}), monkeypatch)
    state: Any = {
        "messages": [
            {"sender": "user", "content": "sou a Ana Lima"}, {"sender": "agent", "content": "Qual o pedido? Ex.: A-77"},
        ],
        "current_message": "não sei",
    }

    def extract(history: bool) -> dict[str, Any]:
        return base.extract_json_fields_with_llm(
            runtime=runtime, extraction_goal="", state=state, schema_hint="", include_history=history
        )

    # O exemplo escrito pela propria loja nao vale como resposta do cliente
    assert extract(True) == {"customer_name": "Ana Lima"}
    assert extract(False) == {}
