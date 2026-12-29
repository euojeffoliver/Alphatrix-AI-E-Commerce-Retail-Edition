"""O que todo canal tem em comum: formato da mensagem e do telefone."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


def normalize_e164_digits(raw: str | None) -> str:
    """+55 11 99999-8888 vira 5511999998888."""
    txt = (raw or "").strip()
    if "@" in txt:
        txt = txt.split("@", 1)[0]
    digits = re.sub(r"\D", "", txt)
    return digits


_WHATSAPP_USER_ID_RE = re.compile(r"[A-Z]{2}\.[A-Za-z0-9.]{1,140}")


def is_whatsapp_user_id(raw: str | None) -> bool:
    """ID que a Meta envia no lugar do telefone de quem usa nome de usuario (ex.: BR.1349...)."""
    return _WHATSAPP_USER_ID_RE.fullmatch(raw or "") is not None


def format_e164_plus(raw: str | None) -> str:
    """O mesmo numero com o + na frente, como fica gravado no banco."""
    digits = normalize_e164_digits(raw)
    return f"+{digits}" if digits else ""


@dataclass
class IncomingChannelMessage:
    """Mensagem recebida, igual para todos os canais."""

    provider: str
    channel: str
    event_id: str
    sender_phone_e164: str | None = None
    sender_external_id: str | None = None
    sender_name: str | None = None
    text: str = ""
    media_id: str | None = None  # sem uso; mensagens ja guardadas na fila ainda trazem o campo
    media_mime_type: str | None = None
    media_filename: str | None = None
    media_bytes: bytes | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


_MEDIA_PLACEHOLDER = {"image": "(foto)", "audio": "(áudio)"}


def media_label(media: dict[str, Any]) -> str:
    """O que aparece no lugar da foto ou do audio enquanto ele nao foi entendido."""
    return media["caption"] or _MEDIA_PLACEHOLDER[media["kind"]]


class ChannelAdapter(Protocol):
    """Interface padrao para adaptadores de canais de mensageria."""

    provider_name: str
    channel_name: str

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]: ...
