"""Sugestoes de produto: melhor, mais barato ou que combina."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.database.models import Category, Inventory, Product
from app.exceptions import DomainValidationError
from app.services.catalog_service import serialize_product
from app.services.operations.common import MAX_DOWNSELL_ALTERNATIVES


# Onde procurar algo mais barato quando a propria categoria nao tem
_RELATED_CATEGORIES: dict[str, tuple[str, ...]] = {
    "cozinha-cafe": ("termicos-bebidas", "eletro-cozinha", "organizacao-casa"),
    "eletro-cozinha": ("cozinha-cafe", "termicos-bebidas", "organizacao-casa"),
    "termicos-bebidas": ("cozinha-cafe", "eletro-cozinha", "organizacao-casa"),
    "organizacao-casa": ("cozinha-cafe", "eletronicos-iluminacao", "termicos-bebidas"),
    "eletronicos-iluminacao": ("organizacao-casa", "eletro-cozinha", "termicos-bebidas"),
}


def _price(product: Product) -> Decimal:
    return Decimal(product.price)


def _featured_first(products: list[Product]) -> list[Product]:
    return sorted(products, key=lambda p: (not p.is_featured, _price(p)))


def _order_upsell(reference: Product, same: list[Product], other: list[Product]) -> list[Product]:
    limit = _price(reference)
    return [
        *sorted((p for p in same if _price(p) > limit), key=_price),
        *sorted((p for p in other if _price(p) > limit), key=_price),
    ]


def _order_downsell(
    reference: Product, same: list[Product], other: list[Product], candidates: list[Product]
) -> list[Product]:
    """Esgota as opcoes mais baratas antes de sugerir itens de mesmo ou maior valor."""
    limit = _price(reference)
    related = _RELATED_CATEGORIES.get(reference.category.slug if reference.category else "", ())

    def distance(product: Product) -> int:
        slug = product.category.slug if product.category else ""
        return related.index(slug) if slug in related else len(related)

    groups = (
        sorted((p for p in same if _price(p) < limit), key=_price, reverse=True),
        sorted((p for p in other if _price(p) < limit), key=lambda p: (distance(p), -_price(p))),
        sorted(same, key=lambda p: abs(_price(p) - limit)),
        sorted(candidates, key=_price),
    )
    # O dicionario tira os repetidos e mantem a ordem
    return list({product.id: product for group in groups for product in group}.values())


def _order_candidates(strategy: str, reference: Product | None, candidates: list[Product]) -> list[Product]:
    if reference is None:
        return _featured_first(candidates)
    same = [p for p in candidates if p.category_id == reference.category_id]
    other = [p for p in candidates if p.category_id != reference.category_id]
    if strategy == "upsell":
        return _order_upsell(reference, same, other) or sorted(candidates, key=_price, reverse=True)
    if strategy == "downsell":
        return _order_downsell(reference, same, other, candidates)
    return _featured_first(other) + _featured_first(same)


def _in_stock(db: Session, *, exclude_id: int | None, category_slug: str | None) -> list[Product]:
    stmt = (
        select(Product)
        .options(joinedload(Product.category), joinedload(Product.inventory))
        .join(Inventory, Inventory.product_id == Product.id)
        .where(
            Product.is_active.is_(True),
            Product.workflow_status == "PUBLISHED",
            (Inventory.quantity_available - Inventory.quantity_reserved) > 0,
        )
    )
    if exclude_id is not None:
        stmt = stmt.where(Product.id != exclude_id)
    if category_slug:
        stmt = stmt.join(Category, Product.category_id == Category.id).where(
            Category.slug == category_slug.strip().lower()
        )
    return list(db.scalars(stmt).all())


def recommend_products_logic(
    db: Session,
    *,
    product_id: int | None = None,
    category_slug: str | None = None,
    strategy: str = "complementary",
    max_results: int = 3,
) -> dict[str, Any]:
    """Recomenda produtos em estoque aplicando regras de upsell, down-sell (max 2) ou complementares."""
    normalized = strategy.strip().lower()
    if normalized not in {"upsell", "downsell", "complementary"}:
        raise DomainValidationError(
            "Tipo de recomendação inválido: use upsell, downsell ou complementary.",
            details={"strategy": strategy},
        )
    limit = min(max_results, MAX_DOWNSELL_ALTERNATIVES if normalized == "downsell" else 5)

    reference: Product | None = None
    if product_id is not None:
        reference = db.scalar(
            select(Product)
            .options(joinedload(Product.category), joinedload(Product.inventory))
            .where(Product.id == product_id, Product.is_active.is_(True))
        )
    candidates = _in_stock(db, exclude_id=reference.id if reference else None, category_slug=category_slug)
    selected = _order_candidates(normalized, reference, candidates)[:limit]

    summary = None
    has_cheaper = bool(selected)
    if reference is not None:
        has_cheaper = any(_price(p) < _price(reference) for p in selected)
        summary = {
            "id": reference.id,
            "sku": reference.sku,
            "name": reference.name,
            "price": f"{_price(reference):.2f}",
        }
    return {
        "strategy": normalized,
        "reference_product_id": reference.id if reference else None,
        "reference_product": summary,
        "has_cheaper_option": has_cheaper,
        "max_alternatives_enforced": limit,
        "recommendations": [serialize_product(p).model_dump(mode="json") for p in selected],
    }
