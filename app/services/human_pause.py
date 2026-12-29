"""Pausa da IA enquanto uma pessoa da equipe atende o cliente no WhatsApp."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.base import utc_now
from app.database.models import Conversation, HumanHandoff
from app.services.mercadopago_account import as_utc
from app.services.panel_settings_service import get_panel_setting

HUMAN_PAUSE_KEY = "human_pause"
HUMAN_PAUSE_DEFAULTS: dict[str, Any] = {"hours": 5}
_TEAM_REPLY = "team_replied_at"


def open_pause(db: Session, conversation: Conversation) -> int | None:
    """Chamado que mantem a IA calada. O prazo conta da ultima resposta da equipe, ou do pedido se ninguem respondeu."""
    context = conversation.context_json or {}
    handoff_id = context.get("paused_by_handoff_id")
    handoff = db.get(HumanHandoff, handoff_id) if handoff_id else None
    if handoff is None or handoff.status == "resolved":
        return None
    since = as_utc(handoff.created_at)
    if context.get(_TEAM_REPLY):
        since = max(since, as_utc(datetime.fromisoformat(context[_TEAM_REPLY])))
    hours = int(get_panel_setting(db, HUMAN_PAUSE_KEY, HUMAN_PAUSE_DEFAULTS)["hours"])
    return handoff.id if since > utc_now() - timedelta(hours=hours) else None


def team_replied(conversation: Conversation) -> bool:
    return bool((conversation.context_json or {}).get(_TEAM_REPLY))


def pause_for_team(conversation: Conversation, handoff_id: int) -> None:
    """Uma pessoa assumiu ou respondeu pelo sistema: a IA se cala e o prazo recomeca. Quem chama faz o commit."""
    conversation.status = "escalated"
    conversation.context_json = {
        **(conversation.context_json or {}),
        "paused_by_handoff_id": handoff_id,
        _TEAM_REPLY: utc_now().isoformat(),
    }


def note_team_reply(db: Session, session_id: str) -> bool:
    """A equipe respondeu pelo celular: recomeca o prazo. Guarda so a hora, nunca o texto."""
    conversation = db.scalar(select(Conversation).where(Conversation.session_id == session_id))
    # Com a pausa vencida quem fala e a IA, e a mensagem dela nao pode calar ela mesma
    if conversation is None or open_pause(db, conversation) is None:
        return False
    conversation.context_json = {**conversation.context_json, _TEAM_REPLY: utc_now().isoformat()}
    db.commit()
    return True
