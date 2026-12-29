"""O que a conversa passa a lembrar depois de um turno: produto em foco, reserva feita e itens ja vistos."""

from __future__ import annotations

import re
from typing import Any
import unicodedata

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.agents.base import extract_phone
from app.agents.product_lookup import as_last_product, shown_entry
from app.database.models import Product
from app.services.stock_list_service import read_items

_MAX_DISCUSSED = 6
# A IA pode encurtar o nome: "Cafeteira Italiana 3 Xícaras" ainda e o mesmo item da lista
_SAME_NAME = 0.75
_PRODUCT_AGENTS = frozenset({"sales", "product", "inventory"})


class TurnMemory:
    def __init__(self, db: Session, known: dict[str, Any], entities: dict[str, Any]) -> None:
        self.db = db
        self.entities = dict(entities)
        self.discussed: list[str] = list(known.get("discussed_products") or [])

    def note(self, message: str, reply: str, tools: list[Any], agent: str) -> dict[str, Any]:
        # O agente que ja disse de qual produto fala sabe mais do que a ultima busca
        chosen = {key: value for key, value in self.entities.items() if key.startswith("last_product_")}
        if phone := extract_phone(message):
            self.entities["whatsapp_sender_phone"] = phone
        for result in tools:
            if isinstance(result, dict) and result.get("ok"):
                self._note_tool(str(result.get("tool")), result.get("data") or {})
        self._note_shown(reply, tools, agent)
        self.entities.update(chosen)
        if self.discussed:
            self.entities["discussed_products"] = self.discussed[-_MAX_DISCUSSED:]
        if "last_product_id" not in self.entities and agent in _PRODUCT_AGENTS:
            self._match_storefront(f"{message} {reply}")
        return self.entities

    def _note_tool(self, tool: str, data: dict[str, Any]) -> None:
        if tool == "get_product_details" and data.get("name"):
            self._see([data])
            self._focus(data)
        elif tool == "search_products" and (items := data.get("items")):
            self._see(items[:3])
            self._focus(items[0])
        elif tool == "check_inventory" and data.get("product_id"):
            if product := self.db.get(Product, int(data["product_id"])):
                self._focus_row(product)
        elif tool == "recommend_products" and data.get("strategy") == "downsell":
            self._see((data.get("recommendations") or [])[:2])
        elif tool in {"add_to_cart", "create_reservation", "change_reservation"}:
            self.entities["last_action"] = "converted"
            if tool != "add_to_cart":
                self._note_reservation(data)

    def _note_shown(self, reply: str, tools: list[Any], agent: str) -> None:
        """Os produtos que o cliente leu na resposta. Um so: e dele que "quero esse" fala."""
        if agent not in _PRODUCT_AGENTS:
            return
        if "shown_products" not in self.entities:
            lines = [set(re.findall(r"[a-z0-9]+", _plain(line))) for line in reply.split("\n")]
            placed: dict[str, tuple[int, dict[str, Any]]] = {}
            for item in _found_products(tools):
                name = str(item.get("name") or "")
                words = set(re.findall(r"[a-z0-9]+", _plain(name)))
                fit = [len(words & line) / len(words) for line in lines] if words else [0.0]
                if max(fit, default=0.0) >= _SAME_NAME:
                    placed.setdefault(_plain(name), (fit.index(max(fit)), shown_entry(item)))
            shown = [entry for _line, entry in sorted(placed.values(), key=lambda pair: pair[0])]
            if not shown:
                return
            self.entities["shown_products"] = shown[:_MAX_DISCUSSED]
        shown = self.entities["shown_products"]
        if len(shown) == 1:
            self.entities.update(as_last_product(shown[0]))

    def _note_reservation(self, data: dict[str, Any]) -> None:
        if data.get("reservation_code"):
            self.entities["last_reservation_code"] = data["reservation_code"]
        if data.get("customer_phone"):
            self.entities["last_reservation_phone"] = data["customer_phone"]

    def _see(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            entry = f"{item.get('name')} ({item.get('sku', '')}) - R$ {item.get('price', '')}"
            if entry not in self.discussed:
                self.discussed.append(entry)

    def _focus(self, product: dict[str, Any]) -> None:
        self.entities.update({f"last_product_{key}": product.get(key) for key in ("id", "sku", "name", "price")})
        self.entities["last_action"] = "browsing"

    def _focus_row(self, row: Product) -> None:
        self._focus({"id": row.id, "sku": row.sku, "name": row.name, "price": f"{row.price:.2f}"})

    def _match_storefront(self, said: str) -> None:
        """O produto veio so do PDF: procura o mesmo item na vitrine, para "quero esse" funcionar."""
        text = _plain(said)
        rows = select(Product).where(Product.is_active.is_(True))
        if words := re.findall(r"[a-z0-9-]{3,}", text)[:5]:
            rows = rows.where(
                or_(*(column.ilike(f"%{word}%") for word in words for column in (Product.sku, Product.name)))
            )
        for product in self.db.scalars(rows.order_by(Product.is_featured.desc()).limit(25)):
            if _plain(product.name) in text or _plain(product.sku) in text:
                self._focus_row(product)
                return


def _found_products(tools: list[Any]) -> list[dict[str, Any]]:
    """Tudo o que as buscas do turno trouxeram, da vitrine e da lista em PDF."""
    found: list[dict[str, Any]] = []
    for result in tools:
        if not isinstance(result, dict) or not result.get("ok"):
            continue
        data = result.get("data") or {}
        if result.get("tool") == "get_product_details":
            found.append(data)
        elif result.get("tool") in {"search_products", "recommend_products", "search_stock_list"}:
            found += data.get("items") or data.get("recommendations") or []
        elif result.get("tool") == "search_knowledge_base":
            for passage in data.get("results") or []:
                found += [
                    {"sku": item.sku, "name": item.shown_name, "list_item": item.name, "price": item.price}
                    for item in read_items(str(passage.get("excerpt") or ""))
                ]
    return found


def _plain(text: str) -> str:
    return "".join(
        char for char in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(char)
    ).lower()
