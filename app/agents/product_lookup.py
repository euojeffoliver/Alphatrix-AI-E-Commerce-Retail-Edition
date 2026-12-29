"""Consultas de produto que vendas, estoque e reserva fazem do mesmo jeito, na vitrine e na lista em PDF."""

from __future__ import annotations

from typing import Any

from app.agents.base import extract_product_search_term, extract_sku
from app.agents.customer_name import without_name
from app.agents.product_cards import cards
from app.agents.turn import AgentTurn, items_of
from app.services.staff_notifications import ON_REQUEST_LINE
from app.text_match import plain, product_words

Product = dict[str, Any]


def product_details(turn: AgentTurn, identifier: Any) -> Product | None:
    found = turn.use("get_product_details", identifier=str(identifier))
    return with_units(found["data"]) if found.get("ok") else None


def with_units(product: Product) -> Product:
    return {**product, "units": int((product.get("inventory") or {}).get("sellable_quantity", 0))}


def from_list(item: dict[str, Any]) -> Product:
    """Um item que so existe na lista em PDF: ainda sem numero no banco."""
    return {"id": None, "description": "", **item}


def named_in(products: list[Product], message: str) -> list[Product]:
    """Dos produtos ja mostrados, os que combinam mais com o que ele escreveu."""
    words = product_words(message)
    counts = [sum(word in plain(str(item.get("name"))) for word in words) for item in products]
    best = max(counts, default=0)
    return [item for item, count in zip(products, counts, strict=True) if count == best] if best else []


def find_products(turn: AgentTurn, message: str, *, limit: int = 5) -> list[Product]:
    """O que combina mais com o pedido, na vitrine e na lista de estoque. A vitrine vem antes no empate."""
    message = without_name(message)
    if sku := extract_sku(message):
        found = product_details(turn, sku)
        return [found] if found else []
    listed = turn.use("search_stock_list", query=message).get("data") or {}
    words = listed.get("words") or product_words(message)
    term = extract_product_search_term(message)
    storefront: dict[Any, Product] = {}
    for word in dict.fromkeys([*words[:3], *([term] if term else [])]):
        for item in items_of(turn.use("search_products", query=word, limit=limit)):
            storefront.setdefault(item["id"], with_units(item))
    candidates = [*storefront.values(), *(from_list(item) for item in listed.get("items") or [])]
    counts = [sum(word in plain(str(item["name"])) for word in words) for item in candidates]
    best = max(counts, default=0)
    if best * 2 < len(words) or not best:
        # Nenhum nome bate, mas a descricao ou a categoria falam do que ele pediu
        def fits(item: Product) -> bool:
            about = plain(f"{item['name']} {item.get('description')} {item.get('category_name')}")
            return sum(word in about for word in words) * 2 >= len(words)

        return [item for item in storefront.values() if fits(item)][:1]
    names: set[str] = set()
    chosen = []
    for item, count in zip(candidates, counts, strict=True):
        if count == best and (name := " ".join(plain(str(item["name"])).split())) not in names:
            names.add(name)
            chosen.append(item)
    return sorted(chosen, key=lambda item: item["units"] <= 0)[:limit]


def fresh(turn: AgentTurn, product: Product) -> Product | None:
    """O mesmo produto com o preco e o saldo de agora."""
    if name := product.get("list_item"):
        items = items_of(turn.use("search_stock_list", query=name, exact=True))
        return from_list(items[0]) if items else None
    return product_details(turn, product.get("id") or product.get("sku"))


def first_match(turn: AgentTurn, term: str | None, *, limit: int = 5) -> Product | None:
    if not term:
        return None
    items = items_of(turn.use("search_products", query=term, limit=limit))
    return items[0] if items else None


def recommend(turn: AgentTurn, product: Product, strategy: str) -> list[Product]:
    wanted = {} if product.get("id") is None else {"product_id": product["id"]}
    found = turn.use("recommend_products", strategy=strategy, max_results=2, **wanted)
    return [with_units(item) for item in items_of(found, "recommendations")]


def out_of_stock_text(turn: AgentTurn, product: Product, question: str) -> str:
    """Avisa a falta e mostra ate 2 opcoes mais baratas que existem no estoque. O que a loja encomenda vem antes."""
    if product.get("available_on_request"):
        return f"{cards([product])}\n\n{on_request_text(product)}"
    # Item da lista em PDF nao tem categoria: a vitrine ofereceria algo sem relacao
    options = recommend(turn, product, "downsell")[:2] if product.get("id") is not None else []
    text = f"No momento, {product['name']} está indisponível no estoque."
    if not options:
        return f"{text} Quer que eu procure outro produto?"
    return f"{text} Estas opções estão disponíveis:\n\n{cards(options)}\n\n{question}"


def on_request_text(product: Product) -> str:
    """O prazo e o link. A compra e no site, porque a loja so procura o fornecedor depois de pago."""
    days = product.get("on_request_days")
    link = product.get("on_request_link")
    text = "Esse produto está sem estoque, mas a loja vende sob encomenda. Você paga pelo site e a loja busca com o fornecedor."
    if days:
        text += f" Prazo estimado: {days}."
    return f"{text}\n\n{ON_REQUEST_LINE}{link}" if link else f"{text} Para encomendar, abra o produto no site da loja."


def shown_entry(product: Product) -> dict[str, Any]:
    """O que a conversa guarda de um produto mostrado, para entender "quero esse" e "a segunda"."""
    kept = {key: product.get(key) for key in ("id", "sku", "name", "list_item")}
    kept["price"] = None if product.get("price") is None else str(product["price"])
    return {key: value for key, value in kept.items() if value is not None}


def as_last_product(product: Product) -> dict[str, Any]:
    """O produto que a conversa passa a chamar de "esse". Vazio, e nao None: None nao apaga o anterior."""
    return {
        "last_product_id": product.get("id") or "",
        "last_product_sku": product["sku"],
        "last_product_name": product["name"],
        "last_product_price": "" if product.get("price") is None else str(product["price"]),
    }
