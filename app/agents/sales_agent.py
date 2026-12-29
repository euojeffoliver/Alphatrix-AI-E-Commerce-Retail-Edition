"""Agente comercial: busca de produtos, precos, upsell/down-sell e carrinho. A reserva fica em sales_reservation."""

from __future__ import annotations

from typing import Any

from app.agents.base import extract_product_search_term, extract_sku, matching_lines
from app.agents.buying import said_quantity
from app.agents.fact_check import has_question
from app.agents.knowledge_gap import GAP_MARKER
from app.agents.product_answer import OFFER, with_offer
from app.agents.product_cards import cards, price_text
from app.agents.product_lookup import (
    Product,
    find_products,
    first_match,
    out_of_stock_text,
    product_details,
    recommend,
    shown_entry,
    with_units,
)
from app.agents.sales_reservation import (
    RESERVATION_CODE_RE,
    answer_reservation_lookup,
    change_fulfillment,
    handle_reservation,
    only_asks,
    pending_question,
)
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of
from app.text_match import product_words

_RESERVATION_WORDS = (
    "reservar", "reserva", "segurar", "retirar na loja", "retirada na loja", "separar na loja",
)
_ADD_WORDS = ("adicionar", "colocar no carrinho", "comprar", "incluir no carrinho")


def format_downsell_proposal(
    *,
    reference_name: str | None,
    reference_price: str | None,
    alternatives: list[dict[str, Any]],
    trigger: str = "objection",
) -> str:
    """Monta proposta curta, limpa e humanizada de down-sell (sem emojis ou markdown)."""
    if not alternatives:
        return (
            "Tudo bem, sem problemas. Se precisar de outro produto ou quiser conferir "
            "outras ofertas da ALPHATRIX depois, estou por aqui para ajudar."
        )

    ref_label = reference_name or "o item que você consultou"
    price_hint = f" ({price_text(reference_price)})" if reference_price else ""

    if trigger == "inactivity":
        intro = (
            f"Vi que você deu uma olhada em {ref_label}{price_hint}. "
            "Se preferir uma opção parecida com um valor mais em conta, separei esta alternativa disponível agora:"
        )
    else:
        intro = (
            f"Entendo perfeitamente. Antes de encerrar, se quiser uma opção parecida com {ref_label}{price_hint} "
            "por um preço menor, temos disponível agora:"
        )

    options = cards([with_units(item) for item in alternatives[:2]])
    closing = (
        "Se alguma dessas opções fizer sentido para você, posso adicionar ao carrinho "
        "ou reservar para retirar na loja ou receber em casa."
    )
    return f"{intro}\n\n{options}\n\n{closing}"


def make_sales_node(runtime: AgentRuntime):
    """Cria o no de vendas: escolhe entre reserva, opcao mais barata, IA com ferramentas e regras."""

    def sales_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("sales", state, runtime)
        if turn.intent == "reservation_change":
            return change_fulfillment(turn)
        if turn.intent == "reservation_lookup" or RESERVATION_CODE_RE.search(turn.message):
            return answer_reservation_lookup(turn)
        if turn.intent == "commercial_downsell":
            return _close_reservation(_offer_cheaper(turn))
        if _wants_reservation(turn):
            return _answer_doubt(turn) or handle_reservation(turn)
        text = turn.think()
        return turn.reply(text) if text is not None else _answer_by_rules(turn)

    return sales_node


def _close_reservation(result: dict[str, Any]) -> dict[str, Any]:
    """ "Deixa pra la": sem isto, a proxima pergunta voltaria para o produto que ele nao quer mais."""
    closed = {"reservation_in_progress": False, "reservation_draft": {}, "asked_quantity": False}
    return {**result, "extracted_entities": {**(result.get("extracted_entities") or {}), **closed}}


def _wants_reservation(turn: AgentTurn) -> bool:
    lower = turn.message.lower()
    return (
        turn.intent == "sales_reservation"
        or bool(turn.memory.get("reservation_in_progress"))
        or any(word in lower for word in _RESERVATION_WORDS)
        or _buys_from_the_list(turn)
    )


def _buys_from_the_list(turn: AgentTurn) -> bool:
    """ "Quero comprar" algo que so existe na lista em PDF: nao vai para o carrinho, entao vira reserva."""
    lower = turn.message.lower()
    if "comprar" not in lower or "carrinho" in lower or has_question(turn.message):
        return False
    found = find_products(turn, turn.message)
    return bool(found) and all(item["id"] is None for item in found)


def _answer_doubt(turn: AgentTurn) -> dict[str, Any] | None:
    """Pergunta no meio da reserva: a IA responde, e a conversa volta para o passo que faltava."""
    if not only_asks(turn):
        return None
    if turn.runtime.llm is None:
        found = find_products(turn, turn.message)
        return _show(turn, found, f"{cards(found)}\n\n{pending_question(turn)}") if found else None
    text = turn.think()
    if not text or GAP_MARKER in text:
        return turn.reply(text) if text else None
    return turn.reply(f"{text}\n\n{pending_question(turn)}".strip())


# O cliente achou caro, recusou ou quis encerrar


def _offer_cheaper(turn: AgentTurn) -> dict[str, Any]:
    refused = _refused_product(turn)
    if str(refused["sku"] or "").startswith("LISTA-"):
        return _offer_cheaper_from_list(turn, refused)
    args = {} if refused["id"] is None else {"product_id": int(refused["id"])}
    found = turn.use("recommend_products", strategy="downsell", max_results=2, **args)
    options = _cheaper_than(refused["price"], items_of(found, "recommendations")[:2])
    reply = turn.write(
        "Você é o atendente comercial da ALPHATRIX. O cliente hesitou, achou caro ou tentou encerrar sem levar o produto.\n"
        "Com simpatia e sem insistência chata, apresente apenas as alternativas mais baratas listadas nos fatos do sistema, "
        "mantendo exatamente os nomes, especificações resumidas e preços em R$, e convide para reservar ou colocar no carrinho se gostar.",
        format_downsell_proposal(
            reference_name=refused["name"],
            reference_price=None if refused["price"] is None else str(refused["price"]),
            alternatives=options,
        ),
    )
    # Uma oferta por produto: o orquestrador le esta marca antes de oferecer de novo
    offered = {"downsell_offered_for_sku": refused["sku"]} if refused["sku"] else {}
    return turn.reply(reply, extracted_entities=turn.remember(**offered))


def _offer_cheaper_from_list(turn: AgentTurn, refused: dict[str, Any]) -> dict[str, Any]:
    """Na lista em PDF nao ha categoria: o parecido e o que comeca com o mesmo nome."""
    kind = (product_words(str(refused["name"])) or [""])[0]
    options = [
        item
        for item in find_products(turn, kind, limit=20)
        if item["units"] > 0
        and item["price"]
        and refused["price"]
        and _amount(item["price"]) < _amount(refused["price"])
    ][:2] if kind else []
    text = format_downsell_proposal(
        reference_name=refused["name"], reference_price=refused["price"], alternatives=options
    )
    shown = {"shown_products": [shown_entry(item) for item in options]} if options else {}
    return turn.reply(text, extracted_entities=turn.remember(downsell_offered_for_sku=refused["sku"], **shown))


def _refused_product(turn: AgentTurn) -> dict[str, Any]:
    """O produto que ele recusou: o citado agora ou, sem citar, o ultimo da conversa."""
    known = {key: turn.memory.get(f"last_product_{key}") or None for key in ("id", "sku", "name", "price")}
    said = extract_sku(turn.message)
    sku = said or known["sku"]
    if sku and (known["id"] is None or sku != known["sku"]):
        found = product_details(turn, sku)
    elif known["id"] is None:
        found = first_match(turn, extract_product_search_term(turn.message), limit=1)
    else:
        found = None
    return {key: found[key] for key in known} if found else {**known, "sku": sku}


def _cheaper_than(price: Any, options: list[Product]) -> list[Product]:
    if price is None:
        return options
    try:
        limit = _amount(price)
        return [item for item in options if _amount(item.get("price", 0)) < limit] or options
    except ValueError:
        return options


def _amount(price: Any) -> float:
    return float(str(price).replace(",", "."))


# Sem IA: as mesmas ferramentas, escolhidas por regra


def _answer_by_rules(turn: AgentTurn) -> dict[str, Any]:
    lower = turn.message.lower()
    if "carrinho" in lower and not any(word in lower for word in ("adicionar", "colocar", "por ", "incluir")):
        return turn.reply(_cart_text(turn))

    found = find_products(turn, turn.message)
    if not found:
        term = extract_product_search_term(turn.message)
        return turn.reply(
            _nothing_exact_text(turn, term)
            if term
            else "Posso ajudar a encontrar produtos, preços, promoções ou montar seu carrinho. Qual item você procura?"
        )
    if len(found) > 1 and not any(word in lower for word in _ADD_WORDS):
        return _show(turn, found, with_offer(found))
    product = found[0]
    if product["units"] <= 0:
        question = "Quer que eu separe alguma delas?"
        return turn.reply(out_of_stock_text(turn, product, question))
    if any(word in lower for word in _ADD_WORDS) and product["id"] is not None:
        return turn.reply(_added_text(turn, product))
    return _show(turn, [product], _quote_text(turn, product))


def _show(turn: AgentTurn, products: list[Product], text: str) -> dict[str, Any]:
    return turn.reply(
        text, extracted_entities=turn.remember(shown_products=[shown_entry(item) for item in products])
    )


def _cart_text(turn: AgentTurn) -> str:
    cart = turn.use("get_cart", include_items=True).get("data", {})
    if not cart.get("items"):
        return (
            "Seu carrinho está vazio no momento. Posso buscar produtos no catálogo "
            "ou recomendar nossas ofertas em destaque para você!"
        )
    lines = [f"- {item['quantity']}x {item['name']} (R$ {item['line_total']})" for item in cart["items"]]
    return (
        "Resumo do seu carrinho ALPHATRIX:\n"
        + "\n".join(lines)
        + f"\nSubtotal: R$ {cart['subtotal']} | Frete: R$ {cart['shipping_fee']} | Total: R$ {cart['total_amount']}."
    )


def _nothing_exact_text(turn: AgentTurn, term: str) -> str:
    """Fora do catalogo: procura nos PDFs da loja e, se nao achar, mostra os destaques."""
    passages = items_of(turn.use("search_knowledge_base", query=turn.message, k=5), "results")
    if passages:
        turn.sources += passages
        lines = [matching_lines(str(hit.get("excerpt", "")), turn.message) for hit in passages[:3]]
        return f"Encontrei isto sobre {term}:\n" + "\n".join(lines) + "\n\nQuer que eu chame a equipe para confirmar?"
    featured = [with_units(item) for item in items_of(turn.use("search_products", in_stock_only=True, limit=4))]
    return f"Não encontrei '{term}' na loja. Estes são nossos destaques disponíveis:\n\n{cards(featured)}"


def _added_text(turn: AgentTurn, product: Product) -> str:
    quantity = said_quantity(turn.message) or 1
    added = turn.use("add_to_cart", product_id=product["id"], quantity=quantity)
    matches = recommend(turn, product, "complementary")
    if not added.get("ok"):
        return f"Não foi possível adicionar ao carrinho: {added.get('error')}."
    cart = added["data"]
    also = ", ".join(f"{item['name']} (R$ {item['price']})" for item in matches)
    return (
        f"Adicionei {quantity}x {product['name']} ao seu carrinho.\n"
        f"Subtotal atual: R$ {cart['subtotal']} | Total com frete: R$ {cart['total_amount']}."
        + (f"\nCombina muito bem com: {also}" if also else "")
    )


def _quote_text(turn: AgentTurn, product: Product) -> str:
    # Item da lista em PDF nao tem categoria: a sugestao da vitrine nao teria relacao
    similar = recommend(turn, product, "upsell") if product["id"] is not None else []
    better = "; ".join(f"{item['name']} ({price_text(item['price'])})" for item in similar)
    return (
        cards([product])
        + (f"\n\n{product['description']}" if product.get("description") else "")
        + (f"\n\nTambém pode te interessar: {better}" if better else "")
        + f"\n\n{OFFER}"
    )
