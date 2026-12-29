"""Formatos de categoria, produto e estoque."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class CategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    slug: str
    description: str | None = None
    parent_id: int | None = None
    display_order: int = 0
    product_count: int = 0


class InventorySummary(BaseModel):
    quantity_available: int
    quantity_reserved: int
    sellable_quantity: int
    is_in_stock: bool
    warehouse_location: str


class ProductAttributeResponse(BaseModel):
    id: int
    attribute_key: str
    attribute_value: str
    unit: str | None = None
    variant_id: int | None = None


class ProductVariantResponse(BaseModel):
    id: int
    sku: str
    title: str
    barcode: str | None = None
    price_override: Decimal | None = None
    stock_available: int
    stock_reserved: int
    sellable_quantity: int
    is_active: bool


class ProductImageResponse(BaseModel):
    id: int
    role: str
    storage_key: str
    public_url: str
    mime_type: str
    is_primary: bool
    version_id: int | None = None


class ProductResponse(BaseModel):
    id: int
    sku: str
    name: str
    slug: str
    description: str
    specifications: dict[str, Any] = Field(default_factory=dict)
    price: Decimal
    image_url: str | None = None
    is_featured: bool
    workflow_status: str = "PUBLISHED"
    showcase_position: int | None = None
    has_variants: bool = False
    on_request: bool = False
    on_request_days: str | None = None
    # A encomenda esta valendo agora: ligada no cadastro e sem estoque
    available_on_request: bool = False
    category_id: int
    category_name: str
    category_slug: str
    inventory: InventorySummary
    variants: list[ProductVariantResponse] = Field(default_factory=list)
    attributes: list[ProductAttributeResponse] = Field(default_factory=list)
    images: list[ProductImageResponse] = Field(default_factory=list)


class ProductListResponse(BaseModel):
    total: int
    items: list[ProductResponse]
