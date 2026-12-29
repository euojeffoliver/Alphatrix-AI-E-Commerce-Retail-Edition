"""Atendimento humano dentro do sistema: quem assume, a conversa com o cliente e a resposta pelo numero da loja.

O colaborador entra por um link so dele, com codigo no WhatsApp. O telefone do cliente nao vai para o
celular pessoal de ninguem: a resposta sai pelo servidor.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import as_utc, utc_now
from app.database.models import Conversation, Customer, HumanHandoff, Message, NotificationRecipient
from app.exceptions import DomainValidationError
from app.services import staff_notifications as notices
from app.services import staff_order_link as links
from app.services.human_pause import pause_for_team
from app.services.public_address_service import public_base_url
from app.services.whatsapp_cloud_service import build_whatsapp_sender
from app.timezone_utils import to_brasilia

EVENT_TYPE = "human_handoff"
MAX_REPLY = 2000
_WATCHING = timedelta(seconds=60)
_SAME_TAP = timedelta(seconds=10)
_META_WINDOW = timedelta(hours=24)
_PROVIDERS = {"wuzapi_": "wuzapi", "meta_": "meta_whatsapp", "evo_": "evolution"}
_WHO = {"user": "customer", "human": "team"}

_EMAIL_RE = re.compile(r"\b[\w.%+-]+@[\w.-]+\.\w{2,}\b")
_LINK_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
# Telefone, CPF ou cartao. O codigo do pedido tem 8 numeros seguidos e continua legivel
_LONG_NUMBER_RE = re.compile(r"(?<![\w-])\+?\(?\d(?:[\s().-]{0,2}\d){9,18}(?!\w)|(?<![\w-])9\d{4}[\s-]?\d{4}(?!\w)")


def clean_summary(text: str | None, limit: int = 600) -> str:
    """O que pode ir para um celular pessoal: sem contato, documento, cartao nem link."""
    line = " ".join((text or "").split())
    line = _LINK_RE.sub("(link removido)", _EMAIL_RE.sub("(e-mail oculto)", line))
    line = _LONG_NUMBER_RE.sub("(número oculto)", line)
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


# Link do colaborador


def _scope(handoff_id: int) -> str:
    return f"handoff:{handoff_id}"


def page_url(settings: Settings, person: NotificationRecipient, handoff_id: int) -> str:
    return f"/equipe/atendimento/{handoff_id}/{links.person_token(settings, person, _scope(handoff_id), links.LINK_TTL)}"


def link_owner(db: Session, settings: Settings, handoff_id: int, token: str) -> NotificationRecipient | None:
    return links.token_owner(db, settings, token, _scope(handoff_id), EVENT_TYPE)


def personal_links(db: Session, settings: Settings, handoff_id: int) -> dict[str, str]:
    """Final do aviso de cada pessoa do setor, por telefone. Vazio sem endereco publico."""
    base_url = public_base_url(db, settings)
    if not base_url:
        return {}
    people = db.scalars(
        select(NotificationRecipient).where(
            NotificationRecipient.event_type == EVENT_TYPE, NotificationRecipient.is_active.is_(True)
        )
    )
    return {
        person.whatsapp_phone: f"\n\n{notices.HANDOFF_LINE}{base_url}{page_url(settings, person, handoff_id)}"
        for person in people
    }


# Quem atende


def holder(db: Session, handoff: HumanHandoff) -> NotificationRecipient | None:
    """Quem assumiu e continua ativo no painel."""
    person = db.get(NotificationRecipient, handoff.recipient_id) if handoff.recipient_id else None
    return person if person is not None and person.is_active and person.event_type == EVENT_TYPE else None


def take(db: Session, handoff: HumanHandoff, person: NotificationRecipient) -> bool:
    """Assume o atendimento e cala a IA nesta conversa. Falso quando um colega foi mais rapido."""
    working = select(NotificationRecipient.id).where(
        NotificationRecipient.is_active.is_(True), NotificationRecipient.event_type == EVENT_TYPE
    )
    taken = db.execute(
        update(HumanHandoff)
        .where(
            HumanHandoff.id == handoff.id,
            HumanHandoff.status != "resolved",
            or_(
                HumanHandoff.recipient_id.is_(None),
                HumanHandoff.recipient_id == person.id,
                HumanHandoff.recipient_id.not_in(working),
            ),
        )
        .values(status="in_progress", recipient_id=person.id, assigned_to=person.recipient_name, seen_at=utc_now())
        .execution_options(synchronize_session=False)
    )
    if taken.rowcount != 1:
        db.rollback()
        return False
    db.refresh(handoff)
    if handoff.conversation is not None:
        pause_for_team(handoff.conversation, handoff.id)
    db.commit()
    return True


def others_open(db: Session, person: NotificationRecipient, handoff_id: int) -> list[HumanHandoff]:
    """Os outros atendimentos que esta pessoa assumiu e ainda nao encerrou."""
    return list(
        db.scalars(
            select(HumanHandoff)
            .where(
                HumanHandoff.recipient_id == person.id,
                HumanHandoff.status == "in_progress",
                HumanHandoff.id != handoff_id,
            )
            .order_by(HumanHandoff.id.desc())
            .limit(20)
        )
    )


def finish(db: Session, handoff: HumanHandoff, *, notes: str | None = None) -> None:
    """Encerra e devolve a conversa para a IA."""
    handoff.status = "resolved"
    if notes is not None:
        handoff.resolution_notes = notes
    if handoff.conversation is not None and handoff.conversation.status == "escalated":
        handoff.conversation.status = "active"
    db.commit()


def mark_seen(db: Session, handoff: HumanHandoff) -> None:
    """A tela esta aberta: a mensagem nova aparece nela, sem outro aviso no WhatsApp."""
    if handoff.seen_at is None or as_utc(handoff.seen_at) < utc_now() - _WATCHING / 3:
        handoff.seen_at = utc_now()
        db.commit()


# Conversa


def customer_name(db: Session, handoff: HumanHandoff) -> str:
    customer = db.get(Customer, handoff.customer_id) if handoff.customer_id else None
    known = ((handoff.conversation.context_json or {}) if handoff.conversation else {}).get("recent_entities") or {}
    return str((customer.name if customer else "") or known.get("customer_name") or "Cliente sem nome")


def customer_phone(db: Session, handoff: HumanHandoff) -> str | None:
    """So para o painel do administrador."""
    provider, recipient = _address(handoff.conversation)
    if provider and recipient:
        return recipient
    customer = db.get(Customer, handoff.customer_id) if handoff.customer_id else None
    return customer.phone if customer else None


def talk(db: Session, handoff: HumanHandoff, *, after: int = 0) -> list[dict[str, Any]]:
    """So o cliente e a equipe, a partir do pedido de atendimento. O que a IA tratou antes esta no resumo."""
    if handoff.conversation_id is None:
        return []
    mine = Message.conversation_id == handoff.conversation_id
    asked_at = db.scalar(
        select(func.max(Message.created_at)).where(
            mine, Message.sender == "user", Message.created_at <= handoff.created_at
        )
    )
    start = asked_at or handoff.created_at
    shown: list[Message] = []
    previous: Message | None = None
    for row in db.scalars(
        select(Message).where(mine, Message.id > after, Message.created_at >= start).order_by(Message.id).limit(500)
    ):
        if row.sender in _WHO:
            shown.append(row)
        elif previous is not None and previous.sender == "user" and previous.created_at > start:
            # Pergunta que a IA respondeu nao e do atendimento humano; o pedido de atendente continua
            shown.remove(previous)
        previous = row
    return [
        {
            "id": row.id,
            "who": _WHO[row.sender],
            "by": (row.metadata_json or {}).get("by", ""),
            "text": row.content,
            "time": f"{to_brasilia(row.created_at):%d/%m %H:%M}",
        }
        for row in shown
    ]


def _address(conversation: Conversation | None) -> tuple[str | None, str | None]:
    """Canal e destino da resposta. (None, None): o cliente esta no chat do site."""
    session_id = conversation.session_id if conversation else ""
    for prefix, provider in _PROVIDERS.items():
        if session_id.startswith(prefix):
            return provider, session_id.removeprefix(prefix)
    return None, None


def is_on_site(handoff: HumanHandoff) -> bool:
    return handoff.conversation is not None and _address(handoff.conversation)[0] is None


def why_not_reply(db: Session, handoff: HumanHandoff) -> str | None:
    """O motivo, quando a resposta nao pode sair por aqui."""
    conversation = handoff.conversation
    if handoff.status == "resolved":
        return "Este atendimento já foi encerrado."
    if conversation is None:
        return "A conversa deste atendimento foi apagada."
    if conversation.channel == "instagram":
        return "Responda pelo Instagram da loja: por aqui só sai mensagem do WhatsApp e do site."
    provider, recipient = _address(conversation)
    if provider == "meta_whatsapp":
        if not (recipient or "").isdigit():
            return "O WhatsApp não mostrou o número deste cliente. Responda pelo aplicativo da loja."
        last = db.scalar(
            select(func.max(Message.created_at)).where(
                Message.conversation_id == conversation.id, Message.sender == "user"
            )
        )
        if last is None or as_utc(last) < utc_now() - _META_WINDOW:
            return "A Meta só aceita resposta livre até 24 horas depois da última mensagem do cliente."
    return None


def reply(
    db: Session,
    settings: Settings,
    handoff: HumanHandoff,
    *,
    text: str,
    by: str,
    transport: httpx.BaseTransport | None = None,
    meta_transport: httpx.BaseTransport | None = None,
    evolution_transport: httpx.BaseTransport | None = None,
) -> str:
    """Grava e envia a resposta. `sent`, `retry` (a fila tenta de novo), `doubt` (pode ter saido) ou `repeated`."""
    body = text.strip()
    if not body:
        raise DomainValidationError("Escreva a resposta antes de enviar.")
    if len(body) > MAX_REPLY:
        raise DomainValidationError(f"A resposta pode ter até {MAX_REPLY} letras.")
    if reason := why_not_reply(db, handoff):
        raise DomainValidationError(reason)
    conversation = handoff.conversation
    assert conversation is not None
    last = db.scalar(
        select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id.desc()).limit(1)
    )
    # Dois toques no botao nao podem virar duas mensagens para o cliente
    if last and last.sender == "human" and last.content == body and as_utc(last.created_at) > utc_now() - _SAME_TAP:
        return "repeated"

    message = Message(
        conversation_id=conversation.id,
        sender="human",
        agent_name="human_handoff",
        modality="text",
        content=body,
        metadata_json={"by": by, "handoff_id": handoff.id},
    )
    db.add(message)
    db.flush()
    handoff.status, handoff.seen_at = "in_progress", utc_now()
    handoff.assigned_to = handoff.assigned_to or by[:120]
    pause_for_team(conversation, handoff.id)
    provider, recipient = _address(conversation)
    if provider is None or not recipient:
        db.commit()
        return "sent"
    marked = notices.mark_reply(
        db, provider=provider, recipient_phone=recipient, message=body, event_id=f"ATD-{handoff.id}-{message.id}"
    )
    db.commit()
    send_as = notices.channel_senders(
        db,
        settings,
        wuzapi_transport=transport,
        meta_transport=meta_transport,
        evolution_transport=evolution_transport,
    )
    outcome = notices.send_reply_once(db, marked, lambda content: send_as(provider, recipient, content))
    return "retry" if outcome == "error" else outcome


def tell_customer_wrote(
    db: Session, settings: Settings, handoff_id: int, *, transport: httpx.BaseTransport | None = None
) -> None:
    """O cliente respondeu a uma pessoa e a tela dela esta fechada. Faz o commit, junto com a mensagem do cliente."""
    handoff = db.get(HumanHandoff, handoff_id)
    waiting = handoff is not None and _first_unanswered(db, handoff)
    if handoff is None or not waiting or (handoff.seen_at and as_utc(handoff.seen_at) > utc_now() - _WATCHING):
        db.commit()
        return
    person = holder(db, handoff)
    result = notices.dispatch_staff_notification(
        department="atendimento_humano",
        event_type=notices.HANDOFF_REPLY,
        message=f"CLIENTE RESPONDEU\nAtendimento: {handoff.id}\nCliente: {customer_name(db, handoff)}",
        reference_code=f"ATD-{handoff.id}",
        db=db,
        settings=settings,
        personal=personal_links(db, settings, handoff.id),
        only=person,
        commit=False,
        wuzapi_transport=transport,
    )
    db.commit()
    client, cfg = build_whatsapp_sender(db, settings, transport=transport)
    notices.send_recorded(db, settings, result, client=client, cfg=cfg)


def _first_unanswered(db: Session, handoff: HumanHandoff) -> bool:
    """Um aviso por vez de falar do cliente: cinco mensagens seguidas nao viram cinco avisos."""
    last_two = db.scalars(
        select(Message.sender)
        .where(Message.conversation_id == handoff.conversation_id)
        .order_by(Message.id.desc())
        .limit(2)
    ).all()
    return list(last_two) == ["user", "human"]
