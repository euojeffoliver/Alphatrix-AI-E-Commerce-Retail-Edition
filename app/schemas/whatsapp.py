"""Ajustes do atendimento da IA, iguais nas duas conexoes do WhatsApp."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.services.whatsapp_conversation import READ_WAITS, REPLY_WAITS


class ConversationOptions(BaseModel):
    read_image: bool
    read_audio: bool
    typing: bool
    read_wait: Literal[READ_WAITS]
    reply_wait: Literal[REPLY_WAITS]
