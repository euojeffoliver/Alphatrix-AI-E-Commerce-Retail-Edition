"""Conversas reais para o gestor corrigir a IA, com os dados pessoais escondidos."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import re
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.base import as_utc
from app.database.models import Conversation, Message
from app.exceptions import ResourceNotFoundError
from app.logging_config import redact_sensitive_text
from app.services.agent_instructions import FILES

SHOWN: Final = 30
_BEFORE: Final = 6
# So quem tem texto editavel. A triagem nao conversa com o cliente
AGENTS: Final = frozenset(FILES) - {"orchestrator"}
# Telefone fixo, CPF sem pontos, CEP e cartao: numero comprido nao ajuda a corrigir a resposta
_LONG_NUMBER = re.compile(r"(?<![\w,.])\d(?:[\s.-]?\d){7,}(?![\w])")
# "Me chamo Ana Souza": vale para quem ainda nao tem cadastro
_SAID_NAME = re.compile(
    r"((?i:me chamo|meu nome (?:completo )?[eé]|aqui [eé] (?:o|a)))\s+[A-ZÀ-Ú][\wÀ-ú]+(?:\s+(?:d[aeo]s?\s+)?[A-ZÀ-Ú][\wÀ-ú]+)*"
)
_MARKS = re.compile(r"\[REDACTED_[A-Z_]+\]")


@dataclass(frozen=True)
class Exchange:
    """Uma resposta da IA, com a pergunta e o que veio antes."""

    message_id: int
    agent: str
    channel: str
    created_at: str
    question: str
    reply: str
    history: list[dict[str, str]]


def _names(conversation: Conversation) -> set[str]:
    customer, user = conversation.customer, conversation.user
    people = [customer.name if customer else "", user.full_name if user else ""]
    return {part for name in people for part in name.split() if len(part) > 2}


def hide_personal_data(text: str, names: Iterable[str] = ()) -> str:
    hidden = _LONG_NUMBER.sub("[escondido]", _MARKS.sub("[escondido]", redact_sensitive_text(text)))
    hidden = _SAID_NAME.sub(r"\1 [nome]", hidden)
    for name in names:
        hidden = re.sub(rf"\b{re.escape(name)}\b", "[nome]", hidden, flags=re.IGNORECASE)
    return hidden.strip()


def _exchange(db: Session, message: Message) -> Exchange | None:
    earlier = db.scalars(
        select(Message)
        .where(Message.conversation_id == message.conversation_id, Message.id < message.id)
        .order_by(Message.id.desc())
        .limit(_BEFORE + 1)
    ).all()
    if not earlier or earlier[0].sender != "user" or not earlier[0].content.strip():
        return None
    names = _names(message.conversation)
    return Exchange(
        message_id=message.id,
        agent=str(message.agent_name),
        channel=message.conversation.channel,
        created_at=as_utc(message.created_at).isoformat(),
        question=hide_personal_data(earlier[0].content, names),
        reply=hide_personal_data(message.content, names),
        history=[
            {"sender": item.sender, "content": hide_personal_data(item.content, names)}
            for item in reversed(earlier[1:])
        ],
    )


def recent(db: Session) -> list[dict[str, Any]]:
    messages = db.scalars(
        select(Message)
        .where(Message.sender == "agent", Message.agent_name.in_(AGENTS))
        .order_by(Message.id.desc())
        .limit(SHOWN)
    )
    found = [exchange for message in messages if (exchange := _exchange(db, message))]
    return [
        {
            "id": item.message_id, "channel": item.channel, "created_at": item.created_at,
            "question": item.question, "reply": item.reply,
        }
        for item in found
    ]


def find(db: Session, message_id: int) -> Exchange:
    message = db.get(Message, message_id)
    exchange = None
    if message is not None and message.sender == "agent" and message.agent_name in AGENTS:
        exchange = _exchange(db, message)
    if exchange is None:
        raise ResourceNotFoundError("Esta conversa não existe mais. Atualize a página.")
    return exchange
