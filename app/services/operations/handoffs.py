"""Pedidos de atendente."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.models import Conversation, Customer, HumanHandoff
from app.services import handoff_desk
from app.services.staff_notifications import (
    build_human_handoff_message,
    dispatch_staff_notification,
)


def _customer_contact(
    db: Session, customer_id: int | None, conv: Conversation | None, *, phone: str | None, name: str | None
) -> tuple[int | None, str | None, str | None]:
    """Cadastro, telefone e nome do cliente. O que ele informou vale mais que o cadastro."""
    phone = (phone or "").strip() or None
    name = (name or "").strip() or None
    customer = db.get(Customer, customer_id) if customer_id is not None else None
    if customer is not None:
        phone = phone or customer.phone or None
        if not name and customer.user is not None:
            name = customer.user.full_name or None
    if not phone and conv is not None and conv.session_id.startswith(("wuzapi_", "meta_")):
        digits = conv.session_id.split("_", 1)[1]
        phone = digits if digits.isdigit() else None
    return customer_id if customer is not None else None, phone, name


def _notify_team(
    db: Session,
    handoff: HumanHandoff,
    *,
    phone: str | None,
    name: str | None,
    from_whatsapp: bool,
    settings: Any,
    wuzapi_transport: Any,
) -> dict[str, Any]:
    personal = handoff_desk.personal_links(db, settings or get_settings(), handoff.id)
    message = build_human_handoff_message(
        handoff_id=handoff.id,
        customer_phone=phone,
        customer_name=name,
        reason=handoff_desk.clean_summary(handoff.reason),
        summary=handoff.summary,
        by_link=bool(personal),
        channel_label="WhatsApp" if from_whatsapp else "Chat do Site",
    )
    return dispatch_staff_notification(
        department="atendimento_humano",
        event_type="human_handoff",
        message=message,
        reference_code=f"ATD-{handoff.id}",
        personal=personal,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
    )


def create_human_handoff_logic(
    db: Session,
    *,
    reason: str,
    context_summary: str,
    priority: str = "medium",
    conversation_id: int | None = None,
    customer_id: int | None = None,
    customer_phone: str | None = None,
    customer_name: str | None = None,
    last_message: str | None = None,
    channel: str | None = None,
    dispatch_whatsapp: bool = True,
    summary: str | None = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Registra o pedido de atendente e avisa a equipe no WhatsApp."""
    normalized_priority = priority.strip().lower()
    if normalized_priority not in {"low", "medium", "high", "urgent"}:
        normalized_priority = "medium"
    conv = db.get(Conversation, conversation_id) if conversation_id is not None else None
    if conv is not None:
        conv.status = "escalated"
    customer_id, phone, name = _customer_contact(
        db, customer_id, conv, phone=customer_phone, name=customer_name
    )
    context = context_summary.strip()
    if phone and phone not in context:
        context = f"{context} | WhatsApp: {phone}"

    handoff = HumanHandoff(
        conversation_id=conversation_id if conv is not None else None,
        customer_id=customer_id,
        reason=reason.strip()[:200],
        priority=normalized_priority,
        status="pending",
        context_summary=context,
        summary=handoff_desk.clean_summary(summary or last_message) or None,
    )
    db.add(handoff)
    db.commit()
    db.refresh(handoff)

    staff_notif: dict[str, Any] | None = None
    if dispatch_whatsapp:
        used = (channel or "", conv.channel if conv else "")
        staff_notif = _notify_team(
            db,
            handoff,
            phone=phone,
            name=name,
            from_whatsapp=any(value.startswith("whatsapp") for value in used),
            settings=settings,
            wuzapi_transport=wuzapi_transport,
        )
    return {
        "handoff_id": handoff.id,
        "conversation_id": handoff.conversation_id,
        "reason": handoff.reason,
        "priority": handoff.priority,
        "status": handoff.status,
        "context_summary": handoff.context_summary,
        "customer_phone": phone,
        "staff_notification": staff_notif,
    }
