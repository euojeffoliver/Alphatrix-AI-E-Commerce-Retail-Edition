"""Schemas Pydantic de checkout (retirada na loja / entrega) e pedidos."""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


# Recados prontos da entrega: o que o cliente ve na compra e o que o entregador recebe.
# Nao ha texto livre, para o produto ou o pagamento nunca chegarem ao entregador.
NEIGHBOR = "neighbor"
DELIVERY_RECEIVERS: dict[str, tuple[str, str]] = {
    "front_desk": ("Pode deixar na portaria ou recepção", "Pode deixar na portaria ou recepção"),
    "anyone": ("Qualquer pessoa no endereço pode receber", "Qualquer pessoa no endereço pode receber"),
    "only_me": ("Entregar somente para mim", "Entregar somente ao próprio cliente"),
    NEIGHBOR: (
        "Se eu não estiver, deixar com o vizinho",
        "Se o cliente não estiver, deixar com o vizinho do número {number}",
    ),
}
DELIVERY_TIPS: dict[str, str] = {
    "call": "Ligar quando chegar",
    "whatsapp": "Avisar pelo WhatsApp quando estiver a caminho",
    "bell_broken": "Interfone ou campainha não funciona, ligar ao chegar",
    "no_bell": "Não tocar a campainha, mandar mensagem",
    "hard_to_find": "Endereço difícil de achar, ligar se precisar",
    "dog": "Cuidado, tem cachorro",
    "business": "Endereço comercial, entregar em horário comercial",
}


def is_pickup_address(value: str | None) -> bool:
    """O texto "Retirada na loja" gravado no pedido, que nao e endereco de ninguem."""
    return (value or "").strip().lower().startswith(("retirada na loja", "retirada presencial"))


class CheckoutRequest(BaseModel):
    """Fechamento da compra, para retirar na loja ou receber em casa."""

    fulfillment_mode: Literal["store_pickup", "delivery"] | None = Field(default=None)
    customer_name: str | None = Field(default=None, max_length=160)
    customer_phone: str | None = Field(default=None, max_length=32)
    shipping_address: str | None = Field(default=None, max_length=500)
    shipping_cep: str | None = Field(default=None, max_length=12)
    coupon_code: str | None = Field(default=None, max_length=32)
    payment_method: Literal[
        "pickup_pix",
        "pickup_card",
        "pickup_cash",
        "simulated_pix",
        "simulated_credit_card",
        "simulated_boleto",
        "mercadopago_sandbox",
        "mercadopago_pix",
        "mercadopago_checkout",
    ] = Field(default="pickup_pix")
    # So na retirada: na entrega valem os recados prontos abaixo
    notes: str | None = Field(default=None, max_length=500)
    delivery_receiver: str | None = Field(default=None, max_length=32)
    delivery_tip: str | None = Field(default=None, max_length=32)
    neighbor_number: str | None = Field(default=None, max_length=12)

    @field_validator(
        "customer_name",
        "customer_phone",
        "shipping_address",
        "shipping_cep",
        "coupon_code",
        "notes",
        "delivery_receiver",
        "delivery_tip",
        "neighbor_number",
        mode="before",
    )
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
            if is_pickup_address(cleaned_addr):
                raise ValueError(
                    "O endereço de entrega está com o texto de retirada na loja. Informe onde você quer receber."
                )
            self._check_delivery_note()

        return self

    def _check_delivery_note(self) -> None:
        if (
            self.notes
            or (self.delivery_receiver and self.delivery_receiver not in DELIVERY_RECEIVERS)
            or (self.delivery_tip and self.delivery_tip not in DELIVERY_TIPS)
        ):
            raise ValueError("Escolha um dos recados prontos para a entrega.")
        if self.delivery_receiver == NEIGHBOR and not re.fullmatch(r"[0-9]{1,6}", self.neighbor_number or ""):
            raise ValueError("Informe só o número da casa ou do apartamento do vizinho.")

    @property
    def delivery_note(self) -> str | None:
        """O recado que o entregador le, montado so com as frases prontas."""
        parts: list[str] = []
        if self.delivery_receiver:
            parts.append(DELIVERY_RECEIVERS[self.delivery_receiver][1].format(number=self.neighbor_number))
        if self.delivery_tip:
            parts.append(DELIVERY_TIPS[self.delivery_tip])
        return ". ".join(parts) or None


class OrderItemResponse(BaseModel):
    product_id: int
    product_sku: str
    product_name: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    on_request: bool = False
    request_note: str | None = None
    request_days: str | None = None


class OrderResponse(BaseModel):
    id: int
    order_number: str
    user_id: int | None
    status: str
    payment_method: str
    payment_status: str
    subtotal: Decimal
    shipping_fee: Decimal
    discount_amount: Decimal = Decimal("0.00")
    coupon_code: str | None = None
    total_amount: Decimal
    shipping_address: str
    notes: str | None = None
    created_at: datetime
    items: list[OrderItemResponse]
    staff_notification: dict[str, Any] | None = None
    checkout_url: str | None = None
    payment_provider: str | None = None
    payment_environment: str | None = None
    status_label: str | None = None
    is_pickup: bool = False
    steps: list[dict[str, Any]] = Field(default_factory=list)
    pickup_deadline: date | None = None


class OrderListResponse(BaseModel):
    total: int
    items: list[OrderResponse]
