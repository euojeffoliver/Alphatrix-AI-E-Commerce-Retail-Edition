"""Busca hibrida de catalogo: SQL lexical/estruturada + similaridade vetorial + revalidacao relacional."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, defer, joinedload, selectinload

from app.database.models import Product
from app.schemas.catalog import ProductListResponse
from app.services.catalog_service import (
    filtered_products,
    product_parts,
    searchable_text,
    serialize_product,
    showcase_order,
)

logger = logging.getLogger(__name__)


def _fold(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()


def _tokenize(text: str) -> list[str]:
    return [tok for tok in re.findall(r"[a-z0-9]{2,}", _fold(text))]


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def build_product_embedding_text(product: Product) -> str:
    """Monta texto descritivo para embedding sem incluir estoque mutavel."""
    attrs = ", ".join(f"{a.attribute_key}: {a.attribute_value}" for a in (product.attributes or []))
    variants = ", ".join(v.title for v in (product.variants or []) if v.is_active)
    cat_name = product.category.name if product.category else ""
    parts = [product.name, cat_name, product.sku, product.description]
    if attrs:
        parts.append(f"Atributos: {attrs}")
    if variants:
        parts.append(f"Variantes: {variants}")
    return "\n".join(p for p in parts if p)


def index_product_embedding(
    db: Session,
    *,
    product_id: int,
    embed_fn: Callable[[str], list[float]],
) -> list[float]:
    """Gera e persiste vetor semantico do produto sem alterar preco ou estoque."""
    product = db.scalar(
        select(Product)
        .options(
            joinedload(Product.category),
            selectinload(Product.attributes),
            selectinload(Product.variants),
        )
        .where(Product.id == product_id)
    )
    if product is None:
        return []
    text_repr = build_product_embedding_text(product)
    vector = [float(x) for x in embed_fn(text_repr)]
    product.embedding_json = vector
    db.commit()
    return vector


# Teto de produtos comparados por busca: evita trazer o catalogo inteiro para a memoria
_MAX_CANDIDATES = 250
_MIN_SIMILARITY = 0.2
_RRF_CONSTANT = 60


def _page(total: int, products: list[Product], modes: dict[int, str]) -> dict[str, Any]:
    items = [serialize_product(p) for p in products]
    return {
        "total": total,
        "items": [item.model_dump(mode="json") for item in items],
        "match_modes": modes,
        "product_list": ProductListResponse(total=total, items=items),
    }


def _sql_page(total: int, products: list[Product]) -> dict[str, Any]:
    return _page(total, products, {p.id: "sql" for p in products})


def _count(db: Session, stmt: Select[tuple[Product]]) -> int:
    return int(db.scalar(stmt.with_only_columns(func.count(Product.id)).order_by(None)) or 0)


def _load_candidates(db: Session, stmt: Select[tuple[Product]], query: str) -> list[Product]:
    """Produtos que entram na comparacao. Em catalogo grande, comeca pelos que citam alguma palavra."""

    def load(chosen: Select[tuple[Product]]) -> list[Product]:
        return list(db.scalars(chosen.limit(_MAX_CANDIDATES)).unique().all())

    if not query or _count(db, stmt) <= _MAX_CANDIDATES:
        return load(stmt)
    newest = stmt.order_by(Product.is_featured.desc(), Product.id.desc())
    mentions = [
        column.ilike(f"%{token}%")
        for token in _tokenize(query)[:4]
        for column in (Product.name, Product.sku, Product.description)
    ]
    return (load(newest.where(or_(*mentions))) if mentions else []) or load(newest)


def _with_attributes(products: list[Product], filters: dict[str, str]) -> list[Product]:
    """Filtro exato por atributos dinamicos (ex.: cor=preto, voltagem=127V)."""
    wanted = {_fold(k): _fold(v) for k, v in filters.items() if k and v}
    matching = []
    for product in products:
        owned = {_fold(a.attribute_key): _fold(a.attribute_value) for a in (product.attributes or [])}
        if all(value in owned.get(key, "") for key, value in wanted.items()):
            matching.append(product)
    return matching


def _positions(scores: list[tuple[int, float]]) -> dict[int, int]:
    """Colocacao de cada produto: 1 para a maior nota."""
    ordered = sorted(scores, key=lambda item: item[1], reverse=True)
    return {product_id: position for position, (product_id, _) in enumerate(ordered, start=1)}


def _lexical_positions(products: list[Product], query: str) -> dict[int, int]:
    """Palavras iguais, sem acentos: codigo exato vale mais que nome, e nome mais que o resto."""
    folded_query = _fold(query)
    tokens = _tokenize(query)
    scores: list[tuple[int, float]] = []
    for product in products:
        text = _fold(searchable_text(product))
        score = 0.0
        if folded_query == _fold(product.sku):
            score += 10.0
        if folded_query in _fold(product.name):
            score += 4.0
        score += sum(1 for token in tokens if token in text) / max(1, len(tokens))
        if score > 0:
            scores.append((product.id, score))
    return _positions(scores)


def _semantic_positions(products: list[Product], vector: list[float] | None) -> dict[int, int]:
    """Significado parecido, pelos vetores gravados nos produtos."""
    scores: list[tuple[int, float]] = []
    for product in products if vector else []:
        stored = product.embedding_json
        if isinstance(stored, list) and stored:
            similarity = _cosine_similarity(vector, [float(v) for v in stored])
            if similarity >= _MIN_SIMILARITY:
                scores.append((product.id, similarity))
    return _positions(scores)


def _embed_query(
    query: str, vector: list[float] | None, embed_fn: Callable[[str], list[float]] | None
) -> list[float] | None:
    if vector is not None or embed_fn is None:
        return vector
    try:
        return [float(x) for x in embed_fn(query)]
    except Exception as exc:
        logger.warning("Embedding semantic fallback ignored (%s); continuing lexical SQL", exc)
        return None


def _fuse(lexical: dict[int, int], semantic: dict[int, int]) -> list[int]:
    """Reciprocal Rank Fusion (RRF): junta as duas listas pela colocacao, nao pela nota."""

    def share(positions: dict[int, int], product_id: int) -> float:
        return 1.0 / (_RRF_CONSTANT + positions[product_id]) if product_id in positions else 0.0

    scored = [(pid, share(lexical, pid) + share(semantic, pid)) for pid in set(lexical) | set(semantic)]
    scored.sort(key=lambda item: item[1], reverse=True)
    return [product_id for product_id, _ in scored]


class HybridSearchService:
    """Busca na vitrine pela palavra e, quando ha vetor, pelo significado."""

    def search(
        self,
        db: Session,
        *,
        query: str | None = None,
        category_slug: str | None = None,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        attribute_filters: dict[str, str] | None = None,
        in_stock_only: bool = False,
        include_drafts: bool = False,
        limit: int = 20,
        query_vector: list[float] | None = None,
        embed_fn: Callable[[str], list[float]] | None = None,
    ) -> dict[str, Any]:
        """Busca da vitrine: junta quem casou pela palavra com quem casou pelo significado.

        Sem texto digitado, vale a ordem da vitrine. Sem vetor, vale so a palavra.
        """
        stmt = filtered_products(
            category_slug=category_slug,
            min_price=min_price,
            max_price=max_price,
            in_stock_only=in_stock_only,
            include_drafts=include_drafts,
        )
        if query_vector is None and embed_fn is None:
            # O vetor pesa mais que o resto do produto e so serve para a busca por significado
            stmt = stmt.options(defer(Product.embedding_json))

        cleaned_query = (query or "").strip()
        if not cleaned_query and not attribute_filters:
            products = db.scalars(showcase_order(stmt).limit(limit)).unique().all()
            return _sql_page(_count(db, stmt), list(products))

        candidates = _load_candidates(db, stmt, cleaned_query)
        if attribute_filters:
            candidates = _with_attributes(candidates, attribute_filters)
        if not cleaned_query:
            ordered = sorted(
                candidates, key=lambda p: (not p.is_featured, p.showcase_position or 999, p.name.lower())
            )
            return _sql_page(len(candidates), ordered[:limit])

        lexical = _lexical_positions(candidates, cleaned_query)
        semantic = _semantic_positions(candidates, _embed_query(cleaned_query, query_vector, embed_fn))
        ranked = _fuse(lexical, semantic)
        products = self._reload(db, ranked[:limit], include_drafts=include_drafts)
        modes = {
            p.id: ("hybrid" if p.id in lexical else "semantic") if p.id in semantic else "lexical"
            for p in products
        }
        return _page(len(ranked), products, modes)

    @staticmethod
    def _reload(db: Session, product_ids: list[int], *, include_drafts: bool) -> list[Product]:
        """Le de novo no banco: preco, estoque e publicacao valem os de agora."""
        if not product_ids:
            return []
        rows = db.scalars(
            select(Product)
            .options(*product_parts())
            .where(Product.id.in_(product_ids), Product.is_active.is_(True))
        )
        by_id = {p.id: p for p in rows.unique().all()}
        fresh = [by_id[pid] for pid in product_ids if pid in by_id]
        return [p for p in fresh if include_drafts or p.workflow_status == "PUBLISHED"]
