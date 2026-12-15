"""Schemas Pydantic do carrinho de compras."""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field


class CartItemAddRequest(BaseModel):
    """Request payload to add a product to the shopping cart."""

    product_id: int = Field(..., gt=0)
    quantity: int = Field(default=1, ge=1, le=99)


class CartItemUpdateRequest(BaseModel):
    """Request payload to update the quantity of an item in the cart (0 removes it)."""

    quantity: int = Field(..., ge=0, le=99)


class CartItemResponse(BaseModel):
    """Single line item inside a cart response."""

    product_id: int
    sku: str
    name: str
    slug: str
    image_url: str | None = None
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    available_stock: int


class CartResponse(BaseModel):
    """Full shopping cart snapshot with calculated totals."""

    cart_token: str
    status: str
    user_id: int | None = None
    total_items: int
    subtotal: Decimal
    shipping_fee: Decimal
    free_shipping_threshold: Decimal
    total_amount: Decimal
    items: list[CartItemResponse]
