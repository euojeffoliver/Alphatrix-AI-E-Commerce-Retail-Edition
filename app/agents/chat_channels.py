"""De onde veio a mensagem: envelope comum aos canais e as marcas de sessao de cada um."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.schemas.chat import ChatMessageResponse

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_EXTERNAL_SESSION_PREFIXES = ("wuzapi_", "meta_", "evo_", "ig_")
_EXTERNAL_CHANNELS = frozenset(
    {"whatsapp", "whatsapp_wuzapi", "whatsapp_meta", "whatsapp_evolution", "instagram"}
)


@dataclass
class ChannelEnvelope:
    """Envelope neutro de mensagem para plugar novos canais sem alterar os agentes."""

    text: str
    session_id: str | None = None
    channel: str = "web_whatsapp_sim"
    modality: str = "text"
    media_path: str | None = None
    media_context: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    sender_phone_e164: str | None = None
    sender_external_id: str | None = None
    media_bytes: bytes | None = None
    media_mime_type: str | None = None
    media_filename: str | None = None
    storage: Any = None
    vision_provider: Any = None
    copy_provider: Any = None
    image_provider: Any = None
    whatsapp_sender: Any = None
    # Resposta que ja vem pronta (ex.: audio que nao deu para ouvir); a pausa da equipe continua valendo
    ready_reply: str | None = None
    # Chamado com a resposta e o chamado aberto, dentro da transacao que grava a conversa
    before_commit: Callable[[str, int | None], None] | None = None
    # Chamado antes de uma ferramenta que faz algo (reserva, troca, chamado), para a marca ser gravada com ele
    mark_started: Callable[[], None] | None = None
    # Uma queda parou esta mensagem no meio: a equipe continua, sem repetir o que ja foi feito
    interrupted: bool = False
    # A mensagem do cliente ja entrou no historico antes da queda
    already_saved: bool = False

    def about_to_commit(self, reply: str, handoff_id: int | None = None) -> None:
        if self.before_commit is not None:
            self.before_commit(reply, handoff_id)


class _Interrupted(Exception):
    """A conversa foi cortada por uma queda e nao deve rodar de novo."""


class ChannelAdapter(Protocol):
    """O que todo canal de conversa precisa saber fazer."""

    channel_name: str

    def normalize_incoming(self, raw_payload: dict[str, Any]) -> ChannelEnvelope: ...

    def format_outgoing(self, response: ChatMessageResponse) -> dict[str, Any]: ...


class WebWhatsAppSimAdapter:
    """O chat do site."""

    channel_name = "web_whatsapp_sim"

    def normalize_incoming(self, raw_payload: dict[str, Any]) -> ChannelEnvelope:
        # Rota publica de texto nunca aceita canais externos privilegiados nem `media_context` arbitrarios
        raw_chan = str(raw_payload.get("channel") or self.channel_name).strip()
        safe_chan = raw_chan if raw_chan in {"web_whatsapp_sim", "web"} else self.channel_name
        return ChannelEnvelope(
            text=str(raw_payload.get("message", "")).strip(),
            session_id=raw_payload.get("session_id"),
            channel=safe_chan,
            modality="text",
            media_path=None,
            media_context={},
        )

    def format_outgoing(self, response: ChatMessageResponse) -> dict[str, Any]:
        return response.model_dump(mode="json")
