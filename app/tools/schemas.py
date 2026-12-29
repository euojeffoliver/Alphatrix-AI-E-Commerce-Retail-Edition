"""Schemas Pydantic v2 para validar os argumentos das ferramentas chamadas pelos agentes."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class SearchProductsInput(BaseModel):
    query: str | None = Field(default=None, max_length=120, description="Keyword, SKU, or product name")
    category_slug: str | None = Field(default=None, max_length=120, description="Optional category slug")
    in_stock_only: bool = Field(default=False, description="Only return products with sellable stock")
    max_price: float | None = Field(default=None, ge=0, description="Optional maximum price in BRL")
    limit: int = Field(default=8, ge=1, le=20)


class GetProductDetailsInput(BaseModel):
    identifier: str = Field(..., min_length=1, max_length=200, description="Product ID, SKU, or slug")


class CheckInventoryInput(BaseModel):
    product_id: int = Field(..., gt=0, description="Numeric product ID in the operational database")


class RecommendProductsInput(BaseModel):
    product_id: int | None = Field(default=None, gt=0, description="Reference product ID")
    category_slug: str | None = Field(default=None, max_length=120)
    strategy: Literal["upsell", "downsell", "complementary"] = Field(
        default="complementary",
        description="Recommendation mode: upsell, downsell (max 2), or complementary",
    )
    max_results: int = Field(default=2, ge=1, le=5)


class AddToCartInput(BaseModel):
    product_id: int = Field(..., gt=0, description="Product ID to add to the customer's cart")
    quantity: int = Field(default=1, ge=1, le=20, description="Units to add")


class GetCartInput(BaseModel):
    include_items: bool = Field(default=True, description="Return current shopping cart items and totals")


class CreateReservationInput(BaseModel):
    product_id: int | None = Field(default=None, gt=0, description="Product ID to reserve")
    list_item: str | None = Field(default=None, max_length=300, description="Nome do item que so existe na lista de estoque")
    fulfillment: Literal["pickup", "delivery"] = Field(
        ...,
        description="Como o cliente disse que quer receber: 'pickup' retira e paga na loja, 'delivery' paga pelo "
        "site e recebe em casa. Se ele ainda não disse, pergunte antes de reservar.",
    )
    quantity: int = Field(default=1, ge=1, le=20, description="Quantity to reserve")
    customer_name: str | None = Field(default=None, max_length=150, description="Nome completo do cliente")
    customer_phone: str | None = Field(default=None, max_length=32, description="Telefone/WhatsApp com DDD do cliente")
    payment_method: str | None = Field(default=None, max_length=80, description="Forma de pagamento prevista (PIX, Cartao, Dinheiro)")
    notes: str | None = Field(default=None, max_length=300)


class ChangeReservationInput(BaseModel):
    reservation_code: str = Field(..., max_length=64, description="Codigo RES- da reserva")
    fulfillment: Literal["pickup", "delivery"] = Field(..., description="'pickup' retira na loja, 'delivery' recebe em casa")


class CheckReservationInput(BaseModel):
    reservation_code: str | None = Field(default=None, max_length=64, description="Codigo RES- da reserva")
    customer_phone: str | None = Field(default=None, max_length=32, description="Telefone/WhatsApp usado na reserva")


class VerifyExchangeOrderInput(BaseModel):
    order_number: str = Field(..., min_length=2, max_length=64, description="Codigo ou numero do pedido real")
    customer_name: str | None = Field(default=None, max_length=150)
    customer_phone: str | None = Field(default=None, max_length=32)
    product_id: int | None = Field(default=None, gt=0)
    product_description: str | None = Field(default=None, max_length=255)


class CheckDeliveryScheduleInput(BaseModel):
    target_date: str = Field(..., description="Target delivery date in YYYY-MM-DD format")


class ScheduleDeliveryInput(BaseModel):
    scheduled_start: str = Field(
        ...,
        description="Data e hora de inicio em formato ISO-8601 (ex.: 2026-12-15T14:00:00Z)",
    )
    address: str | None = Field(default=None, max_length=500, description="Endereco ou setor de recebimento")
    company_name: str | None = Field(default=None, max_length=150, description="Nome da empresa fornecedora")
    driver_name: str | None = Field(default=None, max_length=150, description="Nome do entregador")
    item_quantity: str | None = Field(default=None, max_length=120, description="Quantidade de caixas ou itens")
    supplier_email: str | None = Field(default=None, max_length=255, description="E-mail opcional para convite no Google Calendar")
    order_id: int | None = Field(default=None, gt=0)
    notes: str | None = Field(default=None, max_length=300)


class RescheduleDeliveryInput(BaseModel):
    delivery_id: int = Field(..., gt=0, description="Existing delivery ID to reschedule")
    new_scheduled_start: str = Field(
        ...,
        description="New start datetime in ISO-8601 format (e.g. 2026-12-16T16:00:00Z)",
    )
    notes: str | None = Field(default=None, max_length=300)


class RegisterExchangeRequestInput(BaseModel):
    reason: str = Field(default="Solicitação de troca", min_length=3, max_length=120)
    defect_description: str = Field(
        default="Solicitação de troca para perícia presencial na loja",
        min_length=5,
        max_length=1000,
    )
    order_number: str | None = Field(default=None, max_length=64, description="Numero do pedido do cliente")
    customer_name: str | None = Field(default=None, max_length=150, description="Nome completo do cliente")
    customer_phone: str | None = Field(default=None, max_length=32, description="Telefone/WhatsApp do cliente")
    payment_method: str | None = Field(default=None, max_length=80, description="Forma de pagamento utilizada")
    preferred_schedule: str | None = Field(default=None, max_length=80, description="Data/horario preferido para levar o produto")
    has_photo: bool = Field(default=False, description="Indica se o cliente anexou foto do produto")
    product_id: int | None = Field(default=None, gt=0)
    product_description: str | None = Field(default=None, max_length=255)
    order_id: int | None = Field(default=None, gt=0)
    notes: str | None = Field(default=None, max_length=300)


class SearchKnowledgeBaseInput(BaseModel):
    query: str = Field(..., min_length=2, max_length=500, description="Semantic query for PDF knowledge base")
    k: int = Field(default=6, ge=1, le=12)
    category: str | None = Field(
        default=None,
        max_length=64,
        description="'catalogo' for the full stock list, 'politicas' for store policies and rules, or empty for both",
    )


class SearchStockListInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    exact: bool = Field(default=False, description="O nome inteiro do item, para reler o saldo dele")


class RegisterCandidateInput(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=150)
    email: str | None = Field(default=None, max_length=255)
    position_applied: str = Field(default="Banco de Talentos", min_length=2, max_length=120)
    stock_or_sales_experience: str | None = Field(default=None, max_length=500)
    phone: str | None = Field(default=None, max_length=32)
    experience_summary: str | None = Field(default=None, max_length=2000)
    interview_answers: dict[str, Any] = Field(default_factory=dict)


class CreateHumanHandoffInput(BaseModel):
    reason: str = Field(..., min_length=3, max_length=200, description="Escalation reason")
    context_summary: str = Field(
        ..., min_length=5, max_length=2000, description="Preserved conversation context for human staff"
    )
    priority: Literal["low", "medium", "high", "urgent"] = Field(default="medium")
    customer_phone: str | None = Field(default=None, max_length=32)
    customer_name: str | None = Field(default=None, max_length=150)
    last_message: str | None = Field(default=None, max_length=500)
    channel: str | None = Field(default=None, max_length=64)
    dispatch_whatsapp: bool = Field(default=True)
    summary: str | None = Field(
        default=None, max_length=1000, description="Resumo da conversa para a equipe: o que o cliente quer e o que falta"
    )
