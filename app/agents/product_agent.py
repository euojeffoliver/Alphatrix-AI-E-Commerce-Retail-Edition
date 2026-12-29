"""Agente de produtos: especificacoes tecnicas, comparacoes e identificacao por imagem."""

from __future__ import annotations

from typing import Any

from app.agents.base import extract_product_search_term, extract_sku
from app.agents.product_cards import cards, price_text
from app.agents.product_lookup import recommend, with_units
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of


def make_product_node(runtime: AgentRuntime):
    """Cria o no de produtos. Sem IA, monta a comparacao com os dados do catalogo."""

    def product_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("product", state, runtime)
        text = turn.think()
        return turn.reply(text if text is not None else _answer_by_rules(turn))

    return product_node


def _answer_by_rules(turn: AgentTurn) -> str:
    seen = turn.state.get("media_context") or {}
    in_photo = seen.get("detected_keywords") or seen.get("product_query")
    term = str(in_photo) if in_photo else extract_sku(turn.message) or extract_product_search_term(turn.message)
    products = items_of(turn.use("search_products", query=term, limit=4)) or items_of(
        turn.use("search_products", in_stock_only=True, limit=3)
    )
    lines = [cards([with_units(item)]) + _details(item) for item in products[:3]]
    related = recommend(turn, products[0], "complementary") if products else []
    return (
        "Com base na análise visual enviada, encontrei os produtos mais compatíveis:\n"
        if seen
        else "Análise técnica e comparativo de produtos ALPHATRIX:\n"
    ) + "\n\n".join(lines) + (
        "\n\nProdutos relacionados / semelhantes: "
        + ", ".join(f"{item['name']} ({price_text(item['price'])})" for item in related)
        if related
        else ""
    )


def _details(product: dict[str, Any]) -> str:
    specs = product.get("specifications") or {}
    return "".join(f"\n{str(key).replace('_', ' ').capitalize()}: {value}" for key, value in specs.items())
