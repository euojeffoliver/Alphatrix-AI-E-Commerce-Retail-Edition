"""Schemas Pydantic de checkout simulado e pedidos."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class CheckoutRequest(BaseModel):
    """Simulated checkout request requiring an authenticated customer."""

    shipping_address: str = Field(..., min_length=8, max_length=500)
    payment_method: Literal[
        "simulated_pix", "simulated_credit_card", "simulated_boleto"
    ] = Field(default="simulated_pix")
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("shipping_address")
    @classmethod
    def clean_address(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 8:
            raise ValueError("Shipping address must contain at least 8 characters")
        return cleaned


class OrderItemResponse(BaseModel):
    """Line item persisted in an order snapshot."""

    product_id: int
    product_sku: str
    product_name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


class OrderResponse(BaseModel):
    """Complete order representation returned after simulated checkout or lookup."""

    id: int
    order_number: str
    user_id: int
    status: str
    payment_method: str
    payment_status: str
    subtotal: Decimal
    shipping_fee: Decimal
    total_amount: Decimal
    shipping_address: str
    notes: str | None = None
    created_at: datetime
    items: list[OrderItemResponse]


class OrderListResponse(BaseModel):
    """List of orders belonging to the authenticated customer."""

    total: int
    items: list[OrderResponse]
