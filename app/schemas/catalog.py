"""Schemas Pydantic de categorias, produtos e estoque operacional."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CategoryResponse(BaseModel):
    """Public product category schema."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    description: str | None = None
    product_count: int = 0


class InventorySummary(BaseModel):
    """Operational inventory status derived exclusively from the relational database."""

    quantity_available: int
    quantity_reserved: int
    sellable_quantity: int
    is_in_stock: bool
    warehouse_location: str


class ProductResponse(BaseModel):
    """Public product listing/detail representation with live operational stock."""

    id: int
    sku: str
    name: str
    slug: str
    description: str
    specifications: dict[str, Any] = Field(default_factory=dict)
    price: Decimal
    image_url: str | None = None
    is_featured: bool
    category_id: int
    category_name: str
    category_slug: str
    inventory: InventorySummary


class ProductListResponse(BaseModel):
    """Paginated/filtered product catalog response."""

    total: int
    items: list[ProductResponse]
