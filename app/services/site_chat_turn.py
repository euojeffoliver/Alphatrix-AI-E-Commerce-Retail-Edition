"""Chat do site: responde de uma vez so tudo o que o cliente mandou em seguida, como no WhatsApp."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from sqlalchemy.orm import Session

from app.agents.chat_channels import ChannelEnvelope
from app.core.channels.base import media_label
from app.database.models import User
from app.exceptions import DomainValidationError
from app.schemas.multimodal import ChatTurnPart, ChatTurnResponse
from app.services.ai_quality_service import recorded_turn
from app.services.joined_message import understand_parts
from app.services.site_chat import site_chat_options

_CHANNEL = "web_whatsapp_sim"


def answer_site_turn(
    app: FastAPI,
    db: Session,
    *,
    parts: list[ChatTurnPart],
    files: list[tuple[str, bytes]],
    session_id: str | None,
    user: User | None,
    cart_token: str | None,
) -> ChatTurnResponse:
    """Um turno do chat do site: textos, fotos e audios enviados juntos viram uma mensagem so."""
    reader = app.state.multimodal_service
    queue = iter(files)
    items: list[dict[str, Any]] = []
    for part in parts:
        text = part.text.strip()
        media = None
        if part.kind != "text":
            # Quem sai da pagina no meio da espera manda so o texto: a foto vira "nao pode ser vista"
            name, content = next(queue, ("", b""))
            media = {"kind": part.kind, "caption": text, "name": name, "content": content}
        items.append({"text": text, "media": media})

    def read(media: dict[str, Any]) -> tuple[Any, bytes, str, str]:
        name, content = media["name"], media["content"]
        if not content:
            raise DomainValidationError("O arquivo não chegou.")
        if media["kind"] == "audio":
            result = reader.read_audio(filename=name, content=content)
        else:
            result = reader.read_image(filename=name, content=content, caption=media["caption"] or None)
        return result, content, "", name

    envelope = ChannelEnvelope(
        text="\n".join(item["text"] or media_label(item["media"]) for item in items if item["text"] or item["media"]),
        session_id=session_id,
        channel=_CHANNEL,
    )
    transcripts: list[str | None] = []
    with recorded_turn(conversation_id=session_id, channel=_CHANNEL) as replies:
        if any(item["media"] for item in items):
            options = site_chat_options(db)
            # Nao prende o banco enquanto a IA olha as fotos e ouve os audios
            db.commit()
            transcripts = understand_parts(
                reader,
                envelope,
                items,
                allowed={"image": options["read_image"], "audio": options["read_audio"]},
                read=read,
            )
            # No site o arquivo so serve para a conversa: cadastrar produto por foto e do WhatsApp da gestao
            envelope.media_bytes = envelope.media_mime_type = envelope.media_filename = None
        reply = app.state.chat_service.process_message(
            db,
            envelope=envelope,
            user=user,
            cart_token=cart_token,
            google_transport=getattr(app.state, "google_http_transport", None),
            wuzapi_transport=getattr(app.state, "wuzapi_http_transport", None),
        )
        replies.append(reply)
    return ChatTurnResponse(chat=reply, transcripts=transcripts)
