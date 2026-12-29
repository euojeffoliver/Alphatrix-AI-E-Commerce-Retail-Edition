"""Produtos que so existem na lista de estoque em PDF.

A lista tem milhares de itens e a vitrine tem poucos. Para reservar um item da lista, ele vira um produto no
banco, fora da vitrine: assim a reserva, o link de pagamento e o saldo seguem o mesmo caminho dos outros.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
import hashlib
import re
from typing import Final

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database.models import Category, Inventory, Product
from app.exceptions import DomainValidationError
from app.rag.stock_margin import apply_inventory_safety_buffer
from app.rag.vector_store import FaissVectorStoreManager
from app.text_match import fix_typos, match_scores, plain, product_words, vocabulary

LIST_CATEGORY: Final = "lista-de-estoque"
_MAX_COMPARED: Final = 50
_SMALL_WORDS: Final = frozenset({"de", "da", "do", "das", "dos", "com", "para", "em", "e"})
_VOWEL_RE: Final = re.compile(r"[AEIOUÀ-Ü]", re.IGNORECASE)
_LINE_RE: Final = re.compile(
    r"^\s*(?P<name>[^|\n]+?)\s*\| Estoque: (?P<units>\d+)(?: \| Preço: R\$ (?P<price>[\d.]+,\d{2}))?\s*$", re.MULTILINE
)


@dataclass(frozen=True)
class ListItem:
    name: str
    units: int
    price: Decimal | None
    document_id: int

    @property
    def shown_name(self) -> str:
        """ "PORTA ESCOVA C/2PCS" vira "Porta Escova C/2PCS": medida, codigo e sigla ficam como na lista."""
        return " ".join(_readable(word) for word in self.name.split())

    @property
    def sku(self) -> str:
        """O mesmo nome gera sempre o mesmo codigo: a lista nova atualiza o produto em vez de repetir."""
        return f"LISTA-{hashlib.sha256(plain(self.name).encode()).hexdigest()[:10].upper()}"


def _readable(word: str) -> str:
    if not word.isalpha() or not _VOWEL_RE.search(word):
        return word
    return word.lower() if word.lower() in _SMALL_WORDS else word.capitalize()


def read_items(text: str, document_id: int = 0) -> list[ListItem]:
    return [
        ListItem(
            name=" ".join(line["name"].split()),
            units=int(line["units"]),
            price=Decimal(line["price"].replace(".", "").replace(",", ".")) if line["price"] else None,
            document_id=document_id,
        )
        for line in _LINE_RE.finditer(text)
    ]


def _all_items(manager: FaissVectorStoreManager) -> list[ListItem]:
    """Os itens da lista atual, ja com a unidade de seguranca descontada."""
    found: dict[str, ListItem] = {}
    for doc in manager.all_chunks():
        if doc.metadata.get("category") != "catalogo":
            continue
        text = apply_inventory_safety_buffer(doc.page_content, category="catalogo")
        for item in read_items(text, int(doc.metadata.get("document_id") or 0)):
            known = found.get(item.name)
            # A mesma linha se repete na emenda dos trechos; com a lista nova, vale a mais recente
            if known is None or item.document_id > known.document_id:
                found[item.name] = item
    return list(found.values())


def find_items(
    db: Session, manager: FaissVectorStoreManager, text: str, *, limit: int = 6
) -> tuple[list[ListItem], list[str]]:
    """Os itens que mais combinam com o pedido e as palavras usadas, ja sem erro de digitacao.

    Quem tem saldo e quem comeca pelo nome pedido vem antes.
    """
    words = product_words(text)
    if not words or not (items := _all_items(manager)):
        return [], words
    words = fix_typos(words, vocabulary(item.name for item in items))
    scores = match_scores(words, [item.name for item in items])
    best = max(scores)
    chosen = [item for score, item in zip(scores, items, strict=True) if score and score == best]
    if not chosen or sum(word in plain(chosen[0].name) for word in words) * 2 < len(words):
        return [], words
    chosen.sort(key=lambda item: (item.units <= 0, not plain(item.name).startswith(words[0]), len(item.name)))
    ready = _with_sales(db, chosen[:_MAX_COMPARED])
    return sorted(ready, key=lambda item: item.units <= 0)[:limit], words


def item_named(db: Session, manager: FaissVectorStoreManager, name: str) -> ListItem | None:
    wanted = " ".join(plain(name).split())
    found = [item for item in _all_items(manager) if plain(item.name) == wanted]
    return next(iter(_with_sales(db, found[:1])), None)


def _row(db: Session, item: ListItem) -> Product | None:
    return db.scalar(select(Product).options(joinedload(Product.inventory)).where(Product.sku == item.sku))


def _saved(db: Session, items: list[ListItem]) -> dict[str, Product]:
    skus = [item.sku for item in items]
    rows = db.scalars(select(Product).options(joinedload(Product.inventory)).where(Product.sku.in_(skus)))
    return {row.sku: row for row in rows}


def _with_sales(db: Session, items: list[ListItem]) -> list[ListItem]:
    """O PDF nao sabe do que ja saiu por aqui. Depois da primeira reserva, o saldo vem do banco."""
    saved, ready = _saved(db, items), []
    for item in items:
        row = saved.get(item.sku)
        if row is not None and not row.is_active:
            continue  # o gestor tirou de venda
        if row is not None and row.inventory is not None and row.inventory.warehouse_location == _source(item):
            item = replace(item, units=row.inventory.sellable_quantity)
        ready.append(item)
    return ready


def update_units(db: Session, text: str, document_id: int) -> str:
    """Troca no trecho do PDF o saldo dos itens que ja tiveram reserva ou venda."""
    items = {item.sku: item for item in read_items(text, document_id)}
    for sku, row in (_saved(db, list(items.values())) if items else {}).items():
        item = items[sku]
        if row.inventory is not None and row.inventory.warehouse_location == _source(item):
            before = re.compile(rf"(?m)^(\s*{re.escape(item.name)}\s*\| Estoque: )\d+")
            text = before.sub(rf"\g<1>{row.inventory.sellable_quantity}", text)
    return text


def _source(item: ListItem) -> str:
    return f"Lista de estoque {item.document_id}"


def _list_category(db: Session) -> Category:
    category = db.scalar(select(Category).where(Category.slug == LIST_CATEGORY))
    if category is None:
        # Desligada: nada desta categoria aparece no site
        category = Category(name="Lista de estoque (PDF)", slug=LIST_CATEGORY, is_active=False)
        db.add(category)
        db.flush()
    return category


def product_for(db: Session, item: ListItem) -> Product:
    """O produto deste item no banco, criado na primeira reserva. Quem chama grava."""
    if item.price is None:
        raise DomainValidationError("Este produto está sem preço na lista da loja. Um atendente confirma o valor.")
    product = _row(db, item)
    if product is None:
        try:
            with db.begin_nested():
                product = _new_product(db, item)
        except IntegrityError:
            # Outro cliente pediu o mesmo item neste instante
            product = _row(db, item)
            if product is None:
                raise
    if not product.is_active:
        raise DomainValidationError("Este produto saiu de venda na loja.")
    stock = product.inventory
    if stock is not None and stock.warehouse_location != _source(item):
        # Chegou uma lista nova: preco e saldo passam a ser os dela
        product.price = item.price
        stock.quantity_available = max(stock.quantity_reserved, item.units)
        stock.warehouse_location = _source(item)
    db.flush()
    return product


def _new_product(db: Session, item: ListItem) -> Product:
    product = Product(
        sku=item.sku,
        name=item.shown_name[:200],
        slug=item.sku.lower(),
        description="Produto da lista de estoque em PDF. Não aparece na vitrine.",
        specifications_json={},
        price=item.price,
        category_id=_list_category(db).id,
        workflow_status="DRAFT",
        inventory=Inventory(quantity_available=item.units, min_stock_level=0, warehouse_location=_source(item)),
    )
    db.add(product)
    db.flush()
    return product
