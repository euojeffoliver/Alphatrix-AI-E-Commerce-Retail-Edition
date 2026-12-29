"""Consultas da vitrine. Preco e estoque vem sempre do banco."""

from __future__ import annotations

from decimal import Decimal
import re
import unicodedata
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.database.models import Category, Inventory, Product
from app.exceptions import ResourceNotFoundError
from app.schemas.catalog import (
    CategoryResponse,
    InventorySummary,
    ProductAttributeResponse,
    ProductImageResponse,
    ProductListResponse,
    ProductResponse,
    ProductVariantResponse,
)


def serialize_product(product: Product) -> ProductResponse:
    inv = product.inventory
    if inv is not None:
        inventory_summary = InventorySummary(
            quantity_available=inv.quantity_available,
            quantity_reserved=inv.quantity_reserved,
            sellable_quantity=inv.sellable_quantity,
            is_in_stock=inv.is_in_stock,
            warehouse_location=inv.warehouse_location,
        )
    else:
        inventory_summary = InventorySummary(
            quantity_available=0,
            quantity_reserved=0,
            sellable_quantity=0,
            is_in_stock=False,
            warehouse_location="Matriz-Principal",
        )

    variants = [
        ProductVariantResponse(
            id=v.id,
            sku=v.sku,
            title=v.title,
            barcode=v.barcode,
            price_override=Decimal(v.price_override) if v.price_override is not None else None,
            stock_available=v.stock_available,
            stock_reserved=v.stock_reserved,
            sellable_quantity=max(0, v.stock_available - v.stock_reserved),
            is_active=bool(v.is_active),
        )
        for v in sorted(getattr(product, "variants", []) or [], key=lambda x: (x.display_order, x.id))
        if v.is_active
    ]
    attributes = [
        ProductAttributeResponse(
            id=a.id,
            attribute_key=a.attribute_key,
            attribute_value=a.attribute_value,
            unit=a.unit,
            variant_id=a.variant_id,
        )
        for a in getattr(product, "attributes", []) or []
    ]
    images = [
        ProductImageResponse(
            id=img.id,
            role=img.role,
            storage_key=img.storage_key,
            public_url=img.public_url,
            mime_type=img.mime_type,
            is_primary=bool(img.is_primary),
            version_id=img.version_id,
        )
        for img in sorted(getattr(product, "images", []) or [], key=lambda x: (not x.is_primary, x.display_order, x.id))
    ]

    return ProductResponse(
        id=product.id,
        sku=product.sku,
        name=product.name,
        slug=product.slug,
        description=product.description,
        specifications=product.specifications_json or {},
        price=Decimal(product.price),
        image_url=product.image_url,
        is_featured=product.is_featured,
        workflow_status=getattr(product, "workflow_status", "PUBLISHED"),
        showcase_position=getattr(product, "showcase_position", None),
        has_variants=bool(getattr(product, "has_variants", False) or variants),
        on_request=product.on_request,
        on_request_days=product.on_request_days,
        available_on_request=product.available_on_request,
        category_id=product.category_id,
        category_name=product.category.name if product.category else "",
        category_slug=product.category.slug if product.category else "",
        inventory=inventory_summary,
        variants=variants,
        attributes=attributes,
        images=images,
    )


def list_categories(db: Session) -> list[CategoryResponse]:
    stmt = (
        select(
            Category,
            func.count(Product.id).label("product_count"),
        )
        .outerjoin(
            Product,
            (Product.category_id == Category.id)
            & (Product.is_active.is_(True))
            & (Product.workflow_status == "PUBLISHED"),
        )
        .where(Category.is_active.is_(True))
        .group_by(Category.id)
        .order_by(Category.display_order.asc(), Category.name.asc())
    )
    rows = db.execute(stmt).all()
    return [
        CategoryResponse(
            id=category.id,
            name=category.name,
            slug=category.slug,
            description=category.description,
            parent_id=category.parent_id,
            display_order=category.display_order,
            product_count=int(count),
        )
        for category, count in rows
    ]


def _fold_text(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch)).lower()


def _sweep_expired_reservations(db: Session, *, product_id: int | None = None) -> None:
    """Libera reservas vencidas antes de ler disponibilidade real no catalogo."""
    from app.services.operations_service import expire_overdue_reservations

    expire_overdue_reservations(db, product_id=product_id, commit=True)


def product_parts() -> tuple[Any, ...]:
    """Tudo o que a tela mostra de um produto, carregado junto para nao consultar o banco item a item."""
    return (
        joinedload(Product.category),
        joinedload(Product.inventory),
        selectinload(Product.variants),
        selectinload(Product.attributes),
        selectinload(Product.images),
    )


def filtered_products(
    *,
    category_slug: str | None,
    min_price: Decimal | None,
    max_price: Decimal | None,
    in_stock_only: bool,
    include_drafts: bool,
) -> Select[tuple[Product]]:
    """Produtos ativos com os filtros da vitrine. Usado na busca comum e na hibrida."""
    stmt = (
        select(Product)
        .options(*product_parts())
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
    return stmt


def showcase_order(stmt: Select[tuple[Product]]) -> Select[tuple[Product]]:
    return stmt.order_by(
        Product.is_featured.desc(), Product.showcase_position.asc().nullslast(), Product.name.asc()
    )


def searchable_text(product: Product) -> str:
    """Nome, descricao, codigo, categoria, atributos e variantes em um texto so."""
    attributes = " ".join(f"{a.attribute_key} {a.attribute_value}" for a in (product.attributes or []))
    variants = " ".join(f"{v.sku} {v.title}" for v in (product.variants or []))
    category = product.category.name if product.category else ""
    return f"{product.name} {product.description} {product.sku} {category} {attributes} {variants}"


def _search_without_accents(db: Session, stmt: Select[tuple[Product]], query: str) -> list[Product]:
    """O LIKE do SQLite nao acha "chaleira eletrica" em "Chaleira Elétrica": compara sem acentos."""
    tokens = re.findall(r"[a-z0-9]{2,}", _fold_text(query))
    if not tokens or any(ch in query for ch in ("'", ";", "--")):
        return []
    found = []
    for product in db.scalars(showcase_order(stmt).limit(250)).unique().all():
        haystack = _fold_text(searchable_text(product))
        if all(token in haystack for token in tokens):
            found.append(product)
    return found


def search_products(
    db: Session,
    *,
    query: str | None = None,
    category_slug: str | None = None,
    min_price: Decimal | None = None,
    max_price: Decimal | None = None,
    in_stock_only: bool = False,
    featured_only: bool = False,
    include_drafts: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> ProductListResponse:
    _sweep_expired_reservations(db)
    base_stmt = filtered_products(
        category_slug=category_slug,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        include_drafts=include_drafts,
    )
    if featured_only:
        base_stmt = base_stmt.where(Product.is_featured.is_(True))

    stmt = base_stmt
    cleaned_query = query.strip() if query else ""
    if cleaned_query:
        pattern = f"%{cleaned_query}%"
        stmt = stmt.where(
            or_(
                Product.name.ilike(pattern),
                Product.description.ilike(pattern),
                Product.sku.ilike(pattern),
                Category.name.ilike(pattern),
            )
        )

    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    if cleaned_query and total == 0:
        matched = _search_without_accents(db, base_stmt, cleaned_query)
        total = len(matched)
        products = matched[offset : offset + limit]
    else:
        products = list(db.scalars(showcase_order(stmt).offset(offset).limit(limit)).unique().all())
    return ProductListResponse(total=total, items=[serialize_product(p) for p in products])


def get_product_by_identifier(
    db: Session, identifier: str | int, *, include_drafts: bool = False
) -> ProductResponse:
    """Acha o produto pelo numero, pelo endereco da pagina ou pelo codigo (SKU)."""
    _sweep_expired_reservations(db)
    base_stmt = (
        select(Product)
        .options(*product_parts())
        .where(Product.is_active.is_(True))
    )
    if not include_drafts:
        base_stmt = base_stmt.where(Product.workflow_status == "PUBLISHED")

    product: Product | None = None
    if isinstance(identifier, int) or (isinstance(identifier, str) and identifier.isdigit()):
        product = db.scalar(base_stmt.where(Product.id == int(identifier)))
    else:
        cleaned = str(identifier).strip()
        product = db.scalar(
            base_stmt.where(
                or_(Product.slug == cleaned.lower(), Product.sku == cleaned.upper())
            )
        )

    if product is None:
        raise ResourceNotFoundError(
            "Produto não encontrado.",
            details={"identifier": str(identifier)},
        )

    return serialize_product(product)


def get_product_inventory(db: Session, product_id: int) -> InventorySummary:
    _sweep_expired_reservations(db, product_id=product_id)
    product = db.scalar(
        select(Product)
        .options(joinedload(Product.inventory))
        .where(Product.id == product_id, Product.is_active.is_(True))
    )
    if product is None:
        raise ResourceNotFoundError(
            "Produto não encontrado.",
            details={"product_id": product_id},
        )
    return serialize_product(product).inventory
