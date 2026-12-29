"""Agente de estoque: consulta disponibilidade real no SQL e regras/catalogo no FAISS."""

from __future__ import annotations

import re
from typing import Any, Final

from app.agents.base import matching_lines
from app.agents.product_cards import cards
from app.agents.product_answer import with_offer
from app.agents.product_lookup import find_products
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of


_RULE_RE: Final = re.compile(r"\b(?:manual|garantia|pol[ií]tica|documento|pdf|regra|troca|devolu)", re.IGNORECASE)


def make_inventory_node(runtime: AgentRuntime):
    """Cria o no de estoque. Sem IA, junta o saldo do banco com o que os PDFs dizem."""

    def inventory_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("inventory", state, runtime)
        text = turn.think()
        return turn.reply(text if text is not None else _answer_by_rules(turn))

    return inventory_node


def _answer_by_rules(turn: AgentTurn) -> str:
    products = find_products(turn, turn.message)
    if products and _RULE_RE.search(turn.message) is None:
        return with_offer(products)
    # Manual, garantia e politica da loja estao nos PDFs, junto ou nao com um produto
    stock = f"{cards(products)}\n\n" if products else ""
    if passages := items_of(turn.use("search_knowledge_base", query=turn.message, k=3), "results"):
        turn.sources += passages
        return stock + "\n".join(matching_lines(str(hit.get("excerpt", "")), turn.message) for hit in passages)
    return stock.strip() or "Não encontrei esse produto no estoque. Me diga o nome ou o código dele, e eu verifico."
