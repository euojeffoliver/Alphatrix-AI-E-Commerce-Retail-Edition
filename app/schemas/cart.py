"""Schemas Pydantic do carrinho de compras."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class CartItemAddRequest(BaseModel):
    product_id: int = Field(..., gt=0)
    quantity: int = Field(default=1, ge=1, le=99)


class CartOnRequestRequest(BaseModel):
    """Encomenda: produto sem estoque que a loja busca com o fornecedor depois de pago."""

    product_id: int = Field(..., gt=0)
    quantity: int = Field(default=1, ge=1, le=99)
    note: str | None = Field(default=None, max_length=300)

    @field_validator("note")
    @classmethod
    def _clean_note(cls, value: str | None) -> str | None:
        return " ".join((value or "").split()) or None


class CartItemUpdateRequest(BaseModel):
    """Quantidade nova do item. Zero tira do carrinho."""

    quantity: int = Field(..., ge=0, le=99)


class QuoteRequest(BaseModel):
    """Previa do total no checkout: frete pelo CEP e cupom."""

    fulfillment_mode: Literal["store_pickup", "delivery"] = "delivery"
    cep: str | None = Field(default=None, max_length=12)
    coupon_code: str | None = Field(default=None, max_length=32)


class QuoteResponse(BaseModel):
    subtotal: Decimal
    discount: Decimal
    shipping_fee: Decimal
    total: Decimal
    coupon_code: str | None = None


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
    on_request: bool = False
    on_request_days: str | None = None
    request_note: str | None = None


class CampaignCoupon(BaseModel):
    """Desconto da campanha neste carrinho. O codigo so vem quando ja pode ser usado."""

    status: Literal["ready", "login", "confirm_phone", "unavailable"]
    percent: int
    ends_on: date
    message: str
    code: str | None = None
    discount: Decimal = Decimal("0.00")


class CartResponse(BaseModel):
    cart_token: str
    status: str
    user_id: int | None = None
    total_items: int
    subtotal: Decimal
    shipping_fee: Decimal
    free_shipping_threshold: Decimal
    total_amount: Decimal
    # Loja com frete por CEP: o valor so existe depois de informar o endereco
    shipping_by_cep: bool = False
    items: list[CartItemResponse]
    # `total_amount` ja vem com o desconto da campanha quando ele esta pronto para uso
    campaign_coupon: CampaignCoupon | None = None
