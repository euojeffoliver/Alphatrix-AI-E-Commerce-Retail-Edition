"""Schemas Pydantic dos endpoints multimodais (imagem e audio)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.chat import ChatMessageResponse


class VisionAnalysisSchema(BaseModel):
    summary: str
    product_category: str
    visual_features: list[str] = Field(default_factory=list)
    colors: list[str] = Field(default_factory=list)
    materials: list[str] = Field(default_factory=list)
    detected_keywords: str = ""
    image_kind: str = "product"
    provider: str
    is_live_ai: bool


class TranscriptionSchema(BaseModel):
    transcript: str
    language: str = "pt-BR"
    provider: str
    is_live_ai: bool


class MultimodalChatResponse(BaseModel):
    chat: ChatMessageResponse
    vision_analysis: VisionAnalysisSchema | None = None
    transcription: TranscriptionSchema | None = None


class ChatTurnPart(BaseModel):
    """Uma das mensagens que o cliente mandou em seguida. Foto e audio vem como arquivo, na mesma ordem."""

    kind: Literal["text", "image", "audio"]
    text: str = Field(default="", max_length=2000)


class ChatTurnResponse(BaseModel):
    """Uma resposta so para tudo o que o cliente mandou, com o que foi dito em cada audio."""

    chat: ChatMessageResponse
    transcripts: list[str | None] = Field(default_factory=list)


class MultimodalCapabilitiesResponse(BaseModel):
    model_name: str
    gemini_api_key_configured: bool
    supports_text: bool
    supports_image_input: bool
    supports_audio_input: bool
    active_vision_provider: str
    active_stt_provider: str
    allowed_image_extensions: list[str]
    allowed_audio_extensions: list[str]
    metadata: dict[str, Any] = Field(default_factory=dict)
