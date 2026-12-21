"""Schemas Pydantic de checkout (retirada na loja / entrega) e pedidos."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class CheckoutRequest(BaseModel):
    """Checkout request supporting store pickup reservation and delivery compatibility."""

    fulfillment_mode: Literal["store_pickup", "delivery"] | None = Field(default=None)
    customer_name: str | None = Field(default=None, max_length=160)
    customer_phone: str | None = Field(default=None, max_length=32)
    shipping_address: str | None = Field(default=None, max_length=500)
    payment_method: Literal[
        "pickup_pix",
        "pickup_card",
        "pickup_cash",
        "simulated_pix",
        "simulated_credit_card",
        "simulated_boleto",
        "mercadopago_sandbox",
        "mercadopago_pix",
    ] = Field(default="pickup_pix")
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("customer_name", "customer_phone", "shipping_address", "notes", mode="before")
    @classmethod
    def _strip_optional_strings(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def validate_fulfillment_fields(self) -> "CheckoutRequest":
        mode = self.fulfillment_mode
        if mode is None:
            mode = "store_pickup" if self.payment_method.startswith("pickup_") else "delivery"
            self.fulfillment_mode = mode

        if self.customer_name is not None:
            cleaned_name = " ".join(self.customer_name.split())
            if len(cleaned_name) < 2:
                raise ValueError("Informe seu nome completo com pelo menos 2 letras para reservar.")
            self.customer_name = cleaned_name

        if self.customer_phone is not None:
            digits = re.sub(r"\D", "", self.customer_phone)
            if len(digits) < 8 or len(digits) > 15:
                raise ValueError(
                    "Informe um telefone/WhatsApp válido com DDD (entre 8 e 15 dígitos numéricos)."
                )

        if mode == "store_pickup":
            if not self.customer_name:
                raise ValueError("Informe seu nome completo para enviar a reserva na loja.")
            if not self.customer_phone:
                raise ValueError("Informe seu telefone/WhatsApp com DDD para contato da equipe de vendas.")
        else:
            cleaned_addr = self.shipping_address or ""
            if len(cleaned_addr) < 8:
                raise ValueError("Informe o endereço completo de entrega (mínimo 8 caracteres).")

        return self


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
    staff_notification: dict[str, Any] | None = None
    checkout_url: str | None = None
    payment_provider: str | None = None
    payment_environment: str | None = None


class OrderListResponse(BaseModel):
    """List of orders belonging to the authenticated customer."""

    total: int
    items: list[OrderResponse]
