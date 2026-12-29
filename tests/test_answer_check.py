"""Conferente: a IA nao responde ao cliente com o que a loja nunca informou."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agents.answer_check import check_answer
from app.agents.knowledge_gap import resolve_knowledge_gap

PAPER = {
    "ok": True,
    "tool": "search_knowledge_base",
    "data": {"results": [{"content": "PAPEL SULFITE A4 75G 500 FLS  29,90  40 UN"}]},
}


class FakeChecker:
    """Aponta a cor quando ela nao aparece no que a loja informou."""

    def __init__(self, verdict: str | None = None) -> None:
        self.verdict = verdict
        self.seen: list[str] = []

    def invoke(self, messages: list[Any]) -> SimpleNamespace:
        sent = str(messages[-1].content)
        self.seen.append(sent)
        evidence, answer = sent.split("RESPOSTA:")
        invented = "branc" in answer and "branc" not in evidence
        missing = "FALTA: Papel sulfite A4, cor" if invented else "OK"
        return SimpleNamespace(text=missing if self.verdict is None else self.verdict)


def check(answer: str, llm: Any, *tools: dict[str, Any], message: str = "Qual a cor?") -> dict[str, Any]:
    state = {"messages": [], "tool_results": [], "current_message": message, "channel": "web_whatsapp_sim"}
    runtime = SimpleNamespace(llm=llm, tool_ctx=SimpleNamespace(settings=None, db=None))
    result = check_answer(
        {"final_response": answer, "tool_results": list(tools)}, state=state, runtime=runtime
    )
    return resolve_knowledge_gap(result, state=state, runtime=runtime)


def test_invented_color_becomes_a_person() -> None:
    """Caso real: a loja nao informa a cor do papel e a IA respondeu "branca"."""
    result = check("O papel sulfite A4 é branco.", FakeChecker(), PAPER)
    assert result["requires_human_handoff"] is True and result["final_response"] == ""
    assert "Papel sulfite A4, cor" in result["handoff_reason"]
    assert result["handoff_message"] == (
        "Não tenho essa informação aqui. Vou chamar um atendente para te ajudar."
    )


def test_invention_without_any_lookup_is_also_caught() -> None:
    assert check("Ele é branco.", FakeChecker())["requires_human_handoff"] is True


@pytest.mark.parametrize("verdict", ["OK", "ok.", "", "Tudo certo"])
def test_answer_from_the_store_goes_through(verdict: str) -> None:
    answer = "O papel sulfite A4 de 75 gramas custa R$ 29,90."
    assert check(answer, FakeChecker(verdict), PAPER)["final_response"] == answer


def test_small_talk_and_actions_are_not_checked() -> None:
    llm = FakeChecker("FALTA: qualquer coisa")
    added = {"ok": True, "tool": "add_to_cart", "data": {"quantity": 2}}
    assert check("Olá! Como posso ajudar?", llm)["final_response"]
    assert check("Coloquei 2 pacotes no carrinho.", llm, PAPER, added)["final_response"]
    assert llm.seen == []


GRANOLA = {
    "ok": True,
    "tool": "search_products",
    "data": {
        "total": 1,
        "items": [
            {
                "id": 2,
                "name": "Granola Serra 100g",
                "description": "Granola em flocos, gluten free, 100g",
                "price": "24.90",
                "image_url": "/storage/azul.png",
                "inventory": {"quantity_available": 5, "sellable_quantity": 5, "is_in_stock": True},
            }
        ],
    },
}


def test_wrong_accusation_does_not_block_a_right_answer() -> None:
    """Caso real: o conferente apontou como inventado o estoque que estava no catalogo."""
    answer = "Granola Serra 100g | Preço: R$ 24,90 | Estoque: 5 un."
    for claim in ("Granola Serra 100g Estoque: 5 un.", "Granola Serra 100g, preço R$ 24,90"):
        assert check(answer, FakeChecker(f"FALTA: {claim}"), GRANOLA)["final_response"] == answer
    for claim in ("Granola Serra 100g Estoque: 8 un.", "Granola Serra 100g, cor azul"):
        assert check(answer, FakeChecker(f"FALTA: {claim}"), GRANOLA)["requires_human_handoff"] is True


def test_price_from_a_list_counts_only_for_its_own_line() -> None:
    """O PDF traz "PRODUTO 4 32,5", sem escrever estoque nem preco."""
    price_list = {
        "ok": True,
        "tool": "search_knowledge_base",
        "data": {"results": [{"content": "PAPEL SULFITE A4 NEVADO 500 FLS 75G 4 32,5\nCOLA BRANCA 34 3"}]},
    }
    answer = "Papel Sulfite A4 Nevado 500fls por R$ 32,50, 4 em estoque."
    right = "FALTA: Papel Sulfite A4 Nevado 500fls, preço R$ 32,50"
    assert check(answer, FakeChecker(right), price_list)["final_response"] == answer
    for claim in ("Papel Sulfite A4 Nevado 500fls, estoque 34", "Papel Sulfite A4 Nevado, cor branca"):
        assert check(answer, FakeChecker(f"FALTA: {claim}"), price_list)["requires_human_handoff"] is True


def test_agent_looks_in_the_catalog_before_giving_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Caso real: o agente olhou so os documentos e disse que nao sabia de um produto do catalogo."""
    from app.agents import base

    def call(name: str) -> SimpleNamespace:
        return SimpleNamespace(content="", tool_calls=[{"name": name, "args": {"query": "granola"}, "id": name}])

    def say(text: str) -> SimpleNamespace:
        return SimpleNamespace(content=text, tool_calls=[])

    script = [
        call("search_knowledge_base"),
        say("SEM_INFORMACAO: Granola, glúten"),
        call("search_products"),
        say("A granola não tem glúten."),
    ]
    sent: list[str] = []

    class Agent:
        def bind_tools(self, _tools: Any) -> Agent:
            return self

        def invoke(self, messages: list[Any]) -> SimpleNamespace:
            sent.append(str(messages[-1].content))
            return script.pop(0)

    monkeypatch.setattr(base, "get_tools_for_agent", lambda *_: ["ferramenta"])
    monkeypatch.setattr(base, "store_clock_context", lambda *_: "")
    monkeypatch.setattr(
        base,
        "execute_authorized_tool",
        lambda *, tool_name, **_: GRANOLA if tool_name == "search_products" else PAPER,
    )
    runtime = SimpleNamespace(llm=Agent(), strict_llm=True, tool_ctx=None, model_name="teste")
    result = base.run_llm_tool_loop(
        agent_name="product",
        system_prompt="",
        state={"messages": [], "current_message": "A granola tem glúten?"},
        runtime=runtime,
    )
    assert result is not None and result[0] == "A granola não tem glúten."
    assert "search_products" in sent[2] and "search_knowledge_base" not in sent[2]


# --- Informacoes da operacao, gestao de catalogo e memoria da conversa ---


def run_check(agent: str, answer: str, llm: Any, *tools: dict[str, Any], **state: Any) -> dict[str, Any]:
    full: Any = {"messages": [], "tool_results": [], "current_message": "?", "channel": "web", **state}
    runtime: Any = SimpleNamespace(llm=llm, tool_ctx=SimpleNamespace(settings=object(), db=None))
    result = check_answer(
        {"final_response": answer, "tool_results": list(tools), "assigned_agent": agent},
        state=full, runtime=runtime, agent=agent,
    )
    return resolve_knowledge_gap(result, state=full, runtime=runtime)


class Script:
    """Responde na ordem: primeiro o veredito, depois a resposta refeita."""

    def __init__(self, *replies: str) -> None:
        self.replies, self.seen = list(replies), []

    def invoke(self, messages: list[Any]) -> SimpleNamespace:
        self.seen.append(str(messages[-1].content))
        return SimpleNamespace(text=self.replies.pop(0))


def test_store_policy_nobody_wrote_becomes_a_person() -> None:
    llm = Script("FALTA: estacionamento gratuito")
    result = run_check("operation_info", "Sim, temos estacionamento gratuito.", llm)
    assert result["requires_human_handoff"] is True
    # Politica da loja nunca vai para a pesquisa na internet
    assert result["handoff_reason"] == "Pergunta sem resposta nas informações da loja: estacionamento gratuito"
    assert "Endereço:" in llm.seen[0] and "Prazo de entrega:" in llm.seen[0]


def test_store_hours_survive_a_wrong_accusation() -> None:
    answer = "No sábado abrimos das 9h às 14h."
    assert run_check("operation_info", answer, Script("FALTA: sábado 9h às 14h"))["final_response"] == answer
    wrong = run_check("operation_info", "No sábado abrimos até 18h.", Script("FALTA: sábado até 18h"))
    assert wrong["requires_human_handoff"] is True


def test_greeting_costs_no_extra_call() -> None:
    llm = Script()
    assert run_check("operation_info", "Bom dia!", llm, intent="casual_greeting")["final_response"] == "Bom dia!"
    assert llm.seen == []


TALK = [{"sender": "user", "content": "Quero a garrafa azul"}, {"sender": "agent", "content": "Temos."}]


def test_answer_that_forgot_the_client_is_rewritten_once() -> None:
    llm = Script("ESQUECEU: garrafa azul", "Vou separar a garrafa azul. Pode ser?")
    result = run_check("sales", "Qual cor você quer?", llm, messages=TALK)
    assert result["final_response"] == "Vou separar a garrafa azul. Pode ser?" and len(llm.seen) == 2


@pytest.mark.parametrize(
    "replies",
    [
        ("ESQUECEU: garrafa vermelha de vidro",),
        ("ESQUECEU: garrafa azul", "A garrafa azul sai por R$ 12,00."),
        ("ESQUECEU: garrafa azul", ""),
    ],
)
def test_original_stays_when_the_rewrite_is_not_safe(replies: tuple[str, ...]) -> None:
    """Acusacao que o cliente nunca escreveu, preco novo ou texto vazio."""
    assert run_check("sales", "Qual cor você quer?", Script(*replies), messages=TALK)["final_response"] == "Qual cor você quer?"


def test_action_keeps_what_happened_and_loses_the_invented_price() -> None:
    added = {"ok": True, "tool": "add_to_cart", "data": {"quantity": 2, "total_amount": "97.80"}}
    llm = Script()
    right = "Coloquei 2 no carrinho. O total é R$ 97,80."
    assert run_check("sales", right, llm, added)["final_response"] == right
    wrong = run_check("sales", "Coloquei 2 no carrinho. O total é R$ 80,00.", llm, added)
    assert wrong["final_response"] == "Coloquei 2 no carrinho." and llm.seen == []


PRICE = {"ok": True, "tool": "update_price", "data": {"sku": "AX-001", "name": "Cafeteira", "price": "50.00"}}


def test_manager_gets_the_real_result() -> None:
    failed = {"ok": False, "tool": "publish_product", "error": "Código vencido."}
    answer = "Preço alterado e produto publicado."
    result = run_check(
        "catalog_manager", answer, Script("FALTA: produto publicado"), PRICE, failed, is_verified_manager=True
    )
    assert result["final_response"].splitlines() == [
        "Conferi o resultado no sistema:",
        "Alteração de preço (AX-001 Cafeteira): feito",
        "Publicação: não foi feito. Código vencido.",
    ]
    assert not result.get("requires_human_handoff")
    ok = run_check("catalog_manager", "Preço alterado.", Script("OK"), PRICE, is_verified_manager=True)
    assert ok["final_response"] == "Preço alterado."


def test_manager_is_told_when_nothing_changed() -> None:
    result = run_check("catalog_manager", "Pronto, mudei o preço!", Script("FALTA: mudei o preço"), is_verified_manager=True)
    assert result["final_response"].startswith("Nada foi alterado no catálogo")


def test_manager_still_sees_the_change_when_the_checker_fails() -> None:
    result = run_check("catalog_manager", "Preço alterado.", Script(), PRICE, is_verified_manager=True)
    assert "Alteração de preço (AX-001 Cafeteira): feito" in result["final_response"]


def test_every_agent_is_checked_by_ai_or_by_rule() -> None:
    from app.agents.answer_check import AI_CHECKED_AGENTS
    from app.agents.graph import SPECIALIST_NODE_NAMES

    assert set(SPECIALIST_NODE_NAMES) - AI_CHECKED_AGENTS == {"exchange", "receiving_schedule", "recruitment"}
