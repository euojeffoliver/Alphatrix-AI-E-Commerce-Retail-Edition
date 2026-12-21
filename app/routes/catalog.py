"""Rotas publicas de catalogo, busca de produtos e estoque operacional."""

from __future__ import annotations

from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.schemas.catalog import (
    CategoryResponse,
    InventorySummary,
    ProductListResponse,
    ProductResponse,
)
from app.services import catalog_service
from app.services.hybrid_search_service import HybridSearchService

router = APIRouter(prefix="/api/v1", tags=["Catalog"])


@router.get(
    "/categories",
    response_model=list[CategoryResponse],
    summary="List active product categories",
)
def get_categories(db: Session = Depends(get_db)) -> list[CategoryResponse]:
    return catalog_service.list_categories(db)


@router.get(
    "/products",
    response_model=ProductListResponse,
    summary="Search and filter active e-commerce products",
)
def get_products(
    q: str | None = Query(default=None, max_length=120, description="Search by name, SKU, description, or category"),
    category: str | None = Query(default=None, max_length=140, description="Filter by category slug"),
    min_price: Decimal | None = Query(default=None, ge=0),
    max_price: Decimal | None = Query(default=None, ge=0),
    in_stock_only: bool = Query(default=False),
    featured_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=1000),
    db: Session = Depends(get_db),
) -> ProductListResponse:
    return catalog_service.search_products(
        db,
        query=q,
        category_slug=category,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        featured_only=featured_only,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/catalog/hybrid-search",
    response_model=ProductListResponse,
    summary="Hybrid SQL + semantic catalog search validated against live relational inventory",
)
def hybrid_search_catalog(
    q: str | None = Query(default=None, max_length=120),
    category: str | None = Query(default=None, max_length=140),
    min_price: Decimal | None = Query(default=None, ge=0),
    max_price: Decimal | None = Query(default=None, ge=0),
    in_stock_only: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
) -> ProductListResponse:
    res = HybridSearchService().search(
        db,
        query=q,
        category_slug=category,
        min_price=min_price,
        max_price=max_price,
        in_stock_only=in_stock_only,
        include_drafts=False,
        limit=limit,
    )
    return res["product_list"]


@router.get(
    "/products/{identifier}",
    response_model=ProductResponse,
    summary="Get product details by ID, slug, or SKU",
)
def get_product_detail(
    identifier: str,
    db: Session = Depends(get_db),
) -> ProductResponse:
    return catalog_service.get_product_by_identifier(db, identifier)


@router.get(
    "/products/{product_id}/inventory",
    response_model=InventorySummary,
    summary="Get authoritative operational stock status for a product",
)
def get_product_inventory(
    product_id: int,
    db: Session = Depends(get_db),
) -> InventorySummary:
    return catalog_service.get_product_inventory(db, product_id)
