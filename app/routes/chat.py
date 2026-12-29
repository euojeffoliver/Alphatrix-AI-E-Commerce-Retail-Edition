"""Rotas do chat multiagente (WhatsApp simulado) e fila de atendimento humano."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import HumanHandoff, User
from app.database.session import get_db
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
    audit_context,
    channel_transports,
    require_admin,
    require_site_chat,
)
from app.schemas.chat import (
    ChatMessageRequest,
    ChatMessageResponse,
    ConversationHistoryResponse,
    HandoffChatResponse,
    HandoffReplyRequest,
    HandoffReplyResponse,
    HumanHandoffListResponse,
    HumanHandoffResponse,
    HumanHandoffUpdateRequest,
    InactivityDownsellRequest,
    InactivityDownsellResponse,
    ReceivingScheduleRequest,
    ReceivingScheduleResponse,
)
from app.agents.chat_channels import WebWhatsAppSimAdapter
from app.agents.chat_service import ChatService
from app.services import handoff_desk, operations_service
from app.core.audit import record_audit_log
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.services.site_chat import site_chat_options
from app.timezone_utils import now_brasilia

router = APIRouter(prefix="/api/v1", tags=["Multi-Agent Chat & Handoffs"])

_adapter = WebWhatsAppSimAdapter()


def get_chat_service(request: Request) -> ChatService:
    return request.app.state.chat_service


@router.post("/chat/message", response_model=ChatMessageResponse, dependencies=[Depends(require_site_chat())])
def send_chat_message(
    request: Request,
    payload: ChatMessageRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
    chat_service: ChatService = Depends(get_chat_service),
) -> ChatMessageResponse:
    envelope = _adapter.normalize_incoming(payload.model_dump())
    result = chat_service.process_message(
        db,
        envelope=envelope,
        user=current_user,
        cart_token=cart_token,
        google_transport=getattr(request.app.state, "google_http_transport", None),
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )

    if result.cart_token:
        response.headers[CART_HEADER_NAME] = result.cart_token
        response.set_cookie(
            key=CART_COOKIE_NAME,
            value=result.cart_token,
            max_age=settings.session_max_age_seconds * 7,
            httponly=True,
            samesite="lax",
            secure=settings.app_env == "production",
            path="/",
        )
    return result


@router.post("/chat/inactivity-downsell", response_model=InactivityDownsellResponse)
def trigger_inactivity_downsell(
    payload: InactivityDownsellRequest,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    chat_service: ChatService = Depends(get_chat_service),
) -> InactivityDownsellResponse:
    options = site_chat_options(db)
    if not (options["enabled"] and options["offer"]):
        return InactivityDownsellResponse(triggered=False, session_id=payload.session_id, reason="offer_off")
    return chat_service.trigger_inactivity_downsell(
        db,
        session_id=payload.session_id,
        idle_seconds=payload.idle_seconds,
        requesting_user=current_user,
        min_idle_seconds=options["offer_minutes"] * 60,
    )


@router.get("/deliveries/slots")
def get_receiving_calendar_slots(
    request: Request,
    target_date: str | None = Query(default=None, alias="date", pattern=r"^20\d{2}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        parsed = (
            date.fromisoformat(target_date)
            if target_date
            else (now_brasilia() + timedelta(days=1)).date()
        )
    except ValueError as exc:
        raise DomainValidationError("Essa data não existe. Confira o dia e o mês.") from exc
    raw = operations_service.check_delivery_schedule_logic(
        db,
        target_date=parsed,
        google_transport=getattr(request.app.state, "google_http_transport", None),
    )
    # Remove dados operacionais/PII (`notes`, `delivery_id`) da resposta publica de agenda
    sanitized_occupied = [
        {
            "start": slot["start"],
            "end": slot["end"],
            "slot_time": slot["slot_time"],
            "end_time": slot["end_time"],
            "status": slot["status"],
        }
        for slot in raw.get("occupied_slots", [])
    ]
    return {
        "date": raw["date"],
        "slot_duration_minutes": raw["slot_duration_minutes"],
        "google_calendar_connected": raw["google_calendar_connected"],
        "available_slots": raw["available_slots"],
        "occupied_slots": sanitized_occupied,
        "all_slots": raw["all_slots"],
    }


@router.post(
    "/deliveries/schedule",
    response_model=ReceivingScheduleResponse,
    dependencies=[Depends(require_site_chat())],
)
def schedule_receiving_slot(
    request: Request,
    payload: ReceivingScheduleRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    chat_service: ChatService = Depends(get_chat_service),
) -> ReceivingScheduleResponse:
    return chat_service.schedule_receiving_from_calendar(
        db,
        payload=payload,
        requesting_user=current_user,
        idempotency_key=idempotency_key,
        google_transport=getattr(request.app.state, "google_http_transport", None),
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )


@router.get("/chat/sessions/{session_id}", response_model=ConversationHistoryResponse)
def get_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    chat_service: ChatService = Depends(get_chat_service),
) -> ConversationHistoryResponse:
    return chat_service.get_session_history(
        db, session_id=session_id, requesting_user=current_user
    )


@router.get("/admin/handoffs", response_model=HumanHandoffListResponse)
def list_human_handoffs(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    chat_service: ChatService = Depends(get_chat_service),
) -> HumanHandoffListResponse:
    return chat_service.list_handoffs(db)


@router.patch("/admin/handoffs/{handoff_id}", response_model=HumanHandoffResponse)
def update_human_handoff(
    handoff_id: int,
    payload: HumanHandoffUpdateRequest,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    chat_service: ChatService = Depends(get_chat_service),
) -> HumanHandoffResponse:
    return chat_service.update_handoff(db, handoff_id=handoff_id, payload=payload)


def _handoff(db: Session, handoff_id: int) -> HumanHandoff:
    handoff = db.get(HumanHandoff, handoff_id)
    if handoff is None:
        raise ResourceNotFoundError("Atendimento não encontrado.", details={"handoff_id": handoff_id})
    return handoff


@router.get("/admin/handoffs/{handoff_id}/chat", response_model=HandoffChatResponse)
def open_handoff_chat(
    handoff_id: int,
    request: Request,
    after: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
) -> HandoffChatResponse:
    handoff = _handoff(db, handoff_id)
    if not after:
        record_audit_log(
            db,
            action="handoff.opened",
            actor_user=admin,
            entity_type="human_handoff",
            entity_id=str(handoff.id),
            **audit_context(request),
        )
        db.commit()
    return HandoffChatResponse(
        id=handoff.id,
        status=handoff.status,
        channel=handoff.conversation.channel if handoff.conversation else "",
        customer_name=handoff_desk.customer_name(db, handoff),
        customer_phone=handoff_desk.customer_phone(db, handoff),
        summary=handoff.summary,
        assigned_to=handoff.assigned_to,
        blocked=handoff_desk.why_not_reply(db, handoff),
        messages=handoff_desk.talk(db, handoff, after=after),
    )


@router.post("/admin/handoffs/{handoff_id}/reply", response_model=HandoffReplyResponse)
def reply_handoff(
    handoff_id: int,
    request: Request,
    payload: HandoffReplyRequest,
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
    chat_service: ChatService = Depends(get_chat_service),
) -> HandoffReplyResponse:
    outcome = chat_service.reply_as_team(
        db, _handoff(db, handoff_id), text=payload.text, by=admin.full_name, **channel_transports(request)
    )
    return HandoffReplyResponse(outcome=outcome)
