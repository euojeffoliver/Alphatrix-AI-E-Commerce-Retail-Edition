"""Contratos multicanal compartilhados entre WhatsApp Cloud, Wuzapi, Evolution e Instagram."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol


def normalize_e164_digits(raw: str | None) -> str:
    """Normaliza telefone/JID para digitos E.164 (ex.: +55 11 99999-8888 -> 5511999998888)."""
    txt = (raw or "").strip()
    if "@" in txt:
        txt = txt.split("@", 1)[0]
    digits = re.sub(r"\D", "", txt)
    return digits


def format_e164_plus(raw: str | None) -> str:
    """Formata numero normalizado com prefixo `+` para armazenamento canonico em bindings."""
    digits = normalize_e164_digits(raw)
    return f"+{digits}" if digits else ""


@dataclass
class IncomingChannelMessage:
    """Payload normalizado de entrada vindo de qualquer canal externo."""

    provider: str
    channel: str
    event_id: str
    sender_phone_e164: str | None = None
    sender_external_id: str | None = None
    sender_name: str | None = None
    text: str = ""
    media_id: str | None = None
    media_mime_type: str | None = None
    media_filename: str | None = None
    media_bytes: bytes | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ChannelAdapter(Protocol):
    """Interface padrao para adaptadores de canais de mensageria."""

    provider_name: str
    channel_name: str

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]: ...
