"""Busca hibrida de catalogo: SQL lexical/estruturada + similaridade vetorial + revalidacao relacional."""

from __future__ import annotations

import logging
import math
import re
import unicodedata
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database.models import Category, Inventory, Product, ProductAttribute
from app.schemas.catalog import ProductListResponse, ProductResponse
from app.services.catalog_service import serialize_product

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


class HybridSearchService:
    """Executa busca hibrida (SQL estruturado + semantica vetorial) com revalidacao no banco oficial."""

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
        stmt = (
            select(Product)
            .options(
                joinedload(Product.category),
                joinedload(Product.inventory),
                selectinload(Product.variants),
                selectinload(Product.attributes),
                selectinload(Product.images),
            )
            .join(Category, Product.category_id == Category.id)
            .outerjoin(Inventory, Inventory.product_id == Product.id)
            .where(Product.is_active.is_(True), Category.is_active.is_(True))
        )
        if not include_drafts:
            stmt = stmt.where(Product.workflow_status == "PUBLISHED")
        if category_slug:
            stmt = stmt.where(Category.slug == category_slug.strip().lower())
        if min_price is not None:
            stmt = stmt.where(Product.price >= min_price)
        if max_price is not None:
            stmt = stmt.where(Product.price <= max_price)
        if in_stock_only:
            stmt = stmt.where((Inventory.quantity_available - Inventory.quantity_reserved) > 0)

        cleaned_query = (query or "").strip()
        if not cleaned_query and not attribute_filters:
            total_sql = int(
                db.scalar(stmt.with_only_columns(func.count(Product.id)).order_by(None)) or 0
            )
            ordered = (
                db.scalars(
                    stmt.order_by(
                        Product.is_featured.desc(),
                        Product.showcase_position.asc().nullslast(),
                        Product.name.asc(),
                    ).limit(limit)
                )
                .unique()
                .all()
            )
            serialized = [serialize_product(p) for p in ordered]
            return {
                "total": total_sql,
                "items": [item.model_dump(mode="json") for item in serialized],
                "match_modes": {p.id: "sql" for p in ordered},
                "product_list": ProductListResponse(total=total_sql, items=serialized),
            }

        # Limita varredura inicial no SQL (evita puxar catalogo ilimitado para RAM)
        total_matching = int(
            db.scalar(stmt.with_only_columns(func.count(Product.id)).order_by(None)) or 0
        )
        candidate_stmt = stmt
        if cleaned_query and total_matching > 250:
            tokens_pre = _tokenize(cleaned_query)[:4]
            if tokens_pre:
                like_clauses = []
                for tok in tokens_pre:
                    pat = f"%{tok}%"
                    like_clauses.extend(
                        [Product.name.ilike(pat), Product.sku.ilike(pat), Product.description.ilike(pat)]
                    )
                prefiltered = (
                    db.scalars(
                        stmt.where(or_(*like_clauses))
                        .order_by(Product.is_featured.desc(), Product.id.desc())
                        .limit(250)
                    )
                    .unique()
                    .all()
                )
                candidates = prefiltered or (
                    db.scalars(
                        stmt.order_by(Product.is_featured.desc(), Product.id.desc()).limit(250)
                    )
                    .unique()
                    .all()
                )
            else:
                candidates = (
                    db.scalars(
                        stmt.order_by(Product.is_featured.desc(), Product.id.desc()).limit(250)
                    )
                    .unique()
                    .all()
                )
        else:
            candidates = db.scalars(candidate_stmt.limit(250)).unique().all()

        # Filtro deterministico por atributos dinamicos (ex.: cor=preto, voltagem=127V)
        if attribute_filters:
            wanted = {_fold(k): _fold(v) for k, v in attribute_filters.items() if k and v}
            filtered: list[Product] = []
            for prod in candidates:
                prod_attrs = {
                    _fold(a.attribute_key): _fold(a.attribute_value)
                    for a in (prod.attributes or [])
                }
                if all(wanted_val in prod_attrs.get(wanted_key, "") for wanted_key, wanted_val in wanted.items()):
                    filtered.append(prod)
            candidates = filtered

        if not cleaned_query:
            ordered = sorted(
                candidates,
                key=lambda p: (not p.is_featured, p.showcase_position or 999, p.name.lower()),
            )[:limit]
            serialized = [serialize_product(p) for p in ordered]
            return {
                "total": len(candidates),
                "items": [item.model_dump(mode="json") for item in serialized],
                "match_modes": {p.id: "sql" for p in ordered},
                "product_list": ProductListResponse(total=len(candidates), items=serialized),
            }

        # 1) Ranking lexical sem acentos (SQL + atributos + variantes)
        tokens = _tokenize(cleaned_query)
        lexical_scores: list[tuple[int, float]] = []
        for prod in candidates:
            attrs_txt = " ".join(f"{a.attribute_key} {a.attribute_value}" for a in (prod.attributes or []))
            vars_txt = " ".join(f"{v.sku} {v.title}" for v in (prod.variants or []))
            name_f = _fold(prod.name)
            sku_f = _fold(prod.sku)
            full_f = _fold(
                f"{prod.name} {prod.description} {prod.sku} "
                f"{prod.category.name if prod.category else ''} {attrs_txt} {vars_txt}"
            )
            score = 0.0
            if _fold(cleaned_query) == sku_f:
                score += 10.0
            if _fold(cleaned_query) in name_f:
                score += 4.0
            hits = sum(1 for t in tokens if t in full_f)
            if hits > 0:
                score += hits / max(1, len(tokens))
            if score > 0:
                lexical_scores.append((prod.id, score))
        lexical_scores.sort(key=lambda item: item[1], reverse=True)
        lex_rank = {pid: idx + 1 for idx, (pid, _) in enumerate(lexical_scores)}

        # 2) Ranking semantico vetorial (pgvector / embedding_json)
        q_vec = query_vector
        if q_vec is None and embed_fn is not None:
            try:
                q_vec = [float(x) for x in embed_fn(cleaned_query)]
            except Exception as exc:
                logger.warning("Embedding semantic fallback ignored (%s); continuing lexical SQL", exc)
                q_vec = None

        semantic_scores: list[tuple[int, float]] = []
        if q_vec:
            for prod in candidates:
                vec = prod.embedding_json
                if isinstance(vec, list) and vec:
                    sim = _cosine_similarity(q_vec, [float(v) for v in vec])
                    if sim >= 0.2:
                        semantic_scores.append((prod.id, sim))
            semantic_scores.sort(key=lambda item: item[1], reverse=True)
        sem_rank = {pid: idx + 1 for idx, (pid, _) in enumerate(semantic_scores)}

        # 3) Reciprocal Rank Fusion (RRF) + revalidacao relacional final
        matched_ids = set(lex_rank.keys()) | set(sem_rank.keys())
        rrf_scored: list[tuple[int, float]] = []
        for pid in matched_ids:
            rrf = (1.0 / (60 + lex_rank[pid]) if pid in lex_rank else 0.0) + (
                1.0 / (60 + sem_rank[pid]) if pid in sem_rank else 0.0
            )
            rrf_scored.append((pid, rrf))
        rrf_scored.sort(key=lambda item: item[1], reverse=True)

        top_ids = [pid for pid, _ in rrf_scored[:limit]]
        if not top_ids:
            return {
                "total": 0,
                "items": [],
                "match_modes": {},
                "product_list": ProductListResponse(total=0, items=[]),
            }

        # Revalidacao autoritativa no banco relacional (precos e estoque atuais)
        fresh_rows = (
            db.scalars(
                select(Product)
                .options(
                    joinedload(Product.category),
                    joinedload(Product.inventory),
                    selectinload(Product.variants),
                    selectinload(Product.attributes),
                    selectinload(Product.images),
                )
                .where(Product.id.in_(top_ids), Product.is_active.is_(True))
            )
            .unique()
            .all()
        )
        by_id = {p.id: p for p in fresh_rows}
        ordered_products: list[ProductResponse] = []
        modes: dict[int, str] = {}
        for pid in top_ids:
            prod = by_id.get(pid)
            if prod is None:
                continue
            if not include_drafts and prod.workflow_status != "PUBLISHED":
                continue
            ordered_products.append(serialize_product(prod))
            in_lex = pid in lex_rank
            in_sem = pid in sem_rank
            modes[pid] = "hybrid" if (in_lex and in_sem) else ("semantic" if in_sem else "lexical")

        return {
            "total": len(matched_ids),
            "items": [item.model_dump(mode="json") for item in ordered_products],
            "match_modes": modes,
            "product_list": ProductListResponse(total=len(matched_ids), items=ordered_products),
        }
