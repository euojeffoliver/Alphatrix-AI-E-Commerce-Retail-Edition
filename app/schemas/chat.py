"""Schemas Pydantic do chat multiagente e da fila de escalonamento humano."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessageRequest(BaseModel):
    """Mensagem escrita no chat do site.

    Tipo e descricao de midia nao sao aceitos aqui, senao alguem inventaria o que a IA "viu".
    Foto e audio entram por `/api/v1/chat/image` e `/api/v1/chat/audio`.
    """

    message: str = Field(..., min_length=1, max_length=2000)
    session_id: str | None = Field(default=None, max_length=128)
    channel: str = Field(default="web_whatsapp_sim", max_length=40)


class ChatMessageResponse(BaseModel):
    session_id: str
    channel: str
    intent: str
    assigned_agent: str
    agent_trace: list[str]
    execution_status: str
    response: str
    tool_results: list[dict[str, Any]] = Field(default_factory=list)
    rag_sources: list[dict[str, Any]] = Field(default_factory=list)
    requires_human_handoff: bool = False
    handoff_id: int | None = None
    cart_token: str | None = None
    memory_ttl_seconds: int | None = None
    memory_messages_count: int = 0
    ui_widget: str | None = None
    widget_data: dict[str, Any] | None = None


class PersistedMessageSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    sender: str
    agent_name: str | None = None
    modality: str
    content: str
    media_path: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ConversationHistoryResponse(BaseModel):
    session_id: str
    channel: str
    status: str
    current_agent: str | None = None
    messages: list[PersistedMessageSchema]


class InactivityDownsellRequest(BaseModel):
    """Solicitacao de follow-up comercial apos inatividade do cliente no chat."""

    session_id: str = Field(..., min_length=3, max_length=128)
    idle_seconds: int = Field(default=120, ge=0, le=3600)


class InactivityDownsellResponse(BaseModel):
    """Resposta do gatilho de down-sell por inatividade."""

    triggered: bool
    session_id: str
    reason: str | None = None
    response: str | None = None
    agent_trace: list[str] = Field(default_factory=list)
    reference_product: dict[str, Any] | None = None
    alternatives: list[dict[str, Any]] = Field(default_factory=list)


class ReceivingScheduleRequest(BaseModel):
    """Agendamento de recebimento de mercadorias feito pelo calendario do chat."""

    session_id: str | None = Field(default=None, max_length=128)
    target_date: str = Field(..., pattern=r"^20\d{2}-\d{2}-\d{2}$")
    slot_time: str = Field(..., pattern=r"^(?:08|10|12|14|16|18):00$")
    company_name: str = Field(..., min_length=2, max_length=150)
    driver_name: str = Field(..., min_length=2, max_length=150)
    item_quantity: str | None = Field(default=None, max_length=120)
    supplier_email: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=300)


class ReceivingScheduleResponse(BaseModel):
    """Confirmacao de agendamento de recebimento com janela exclusiva de 2 horas."""

    delivery_id: int
    session_id: str | None = None
    date: str
    start_time: str
    end_time: str
    company_name: str
    driver_name: str
    item_quantity: str | None = None
    supplier_email: str | None = None
    google_event_link: str | None = None
    google_sync_status: str | None = None
    confirmation_message: str


class HumanHandoffResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int | None = None
    customer_id: int | None = None
    reason: str
    priority: str
    status: str
    context_summary: str
    summary: str | None = None
    assigned_to: str | None = None
    resolution_notes: str | None = None
    # So na lista do painel
    customer_name: str | None = None
    customer_phone: str | None = None
    created_at: datetime
    updated_at: datetime


class HumanHandoffListResponse(BaseModel):
    total: int
    items: list[HumanHandoffResponse]


class HandoffLine(BaseModel):
    id: int
    who: Literal["customer", "team"]
    by: str = ""
    text: str
    time: str


class HandoffChatResponse(BaseModel):
    """O atendimento aberto no painel: resumo, conversa com a pessoa e se da para responder."""

    id: int
    status: str
    channel: str
    customer_name: str
    customer_phone: str | None = None
    summary: str | None = None
    assigned_to: str | None = None
    blocked: str | None = None
    messages: list[HandoffLine]


class HandoffReplyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class HandoffReplyResponse(BaseModel):
    outcome: Literal["sent", "retry", "doubt", "repeated"]


class HumanHandoffUpdateRequest(BaseModel):
    status: Literal["pending", "in_progress", "resolved"]
    assigned_to: str | None = Field(default=None, max_length=120)
    resolution_notes: str | None = Field(default=None, max_length=1000)
