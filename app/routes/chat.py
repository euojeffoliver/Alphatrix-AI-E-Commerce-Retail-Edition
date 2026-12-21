"""Rotas do chat multiagente (WhatsApp simulado) e fila de atendimento humano."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
    require_admin,
)
from app.schemas.chat import (
    ChatMessageRequest,
    ChatMessageResponse,
    ConversationHistoryResponse,
    HumanHandoffListResponse,
    HumanHandoffResponse,
    HumanHandoffUpdateRequest,
    InactivityDownsellRequest,
    InactivityDownsellResponse,
    ReceivingScheduleRequest,
    ReceivingScheduleResponse,
)
from app.agents.chat_service import ChatService, WebWhatsAppSimAdapter
from app.services import operations_service
from app.timezone_utils import now_brasilia

router = APIRouter(prefix="/api/v1", tags=["Multi-Agent Chat & Handoffs"])

_adapter = WebWhatsAppSimAdapter()


def get_chat_service(request: Request) -> ChatService:
    """Return the ChatService bound to the active FastAPI application state."""
    return request.app.state.chat_service


@router.post(
    "/chat/message",
    response_model=ChatMessageResponse,
    summary="Send a message to the ALPHATRIX LangGraph multi-agent ecosystem",
)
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


@router.post(
    "/chat/inactivity-downsell",
    response_model=InactivityDownsellResponse,
    summary="Trigger proactive cheaper-alternative down-sell after 2 minutes of customer silence",
)
def trigger_inactivity_downsell(
    payload: InactivityDownsellRequest,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    chat_service: ChatService = Depends(get_chat_service),
) -> InactivityDownsellResponse:
    return chat_service.trigger_inactivity_downsell(
        db,
        session_id=payload.session_id,
        idle_seconds=payload.idle_seconds,
        requesting_user=current_user,
    )


@router.get(
    "/deliveries/slots",
    summary="List available and occupied 2-hour receiving slots for a calendar date",
)
def get_receiving_calendar_slots(
    request: Request,
    target_date: str | None = Query(default=None, alias="date", pattern=r"^20\d{2}-\d{2}-\d{2}$"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parsed = (
        date.fromisoformat(target_date)
        if target_date
        else (now_brasilia() + timedelta(days=1)).date()
    )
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
    summary="Book a supplier receiving 2-hour window directly from the chat calendar",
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


@router.get(
    "/chat/sessions/{session_id}",
    response_model=ConversationHistoryResponse,
    summary="Retrieve persisted conversation history for a chat session",
)
def get_chat_session(
    session_id: str,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    chat_service: ChatService = Depends(get_chat_service),
) -> ConversationHistoryResponse:
    return chat_service.get_session_history(
        db, session_id=session_id, requesting_user=current_user
    )


@router.get(
    "/admin/handoffs",
    response_model=HumanHandoffListResponse,
    summary="List Human-in-the-Loop escalations (Admin only)",
)
def list_human_handoffs(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    chat_service: ChatService = Depends(get_chat_service),
) -> HumanHandoffListResponse:
    return chat_service.list_handoffs(db)


@router.patch(
    "/admin/handoffs/{handoff_id}",
    response_model=HumanHandoffResponse,
    summary="Assign or resolve a Human-in-the-Loop escalation (Admin only)",
)
def update_human_handoff(
    handoff_id: int,
    payload: HumanHandoffUpdateRequest,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    chat_service: ChatService = Depends(get_chat_service),
) -> HumanHandoffResponse:
    return chat_service.update_handoff(db, handoff_id=handoff_id, payload=payload)
