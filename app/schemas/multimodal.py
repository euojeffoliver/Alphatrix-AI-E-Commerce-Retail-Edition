"""Schemas Pydantic dos endpoints multimodais (imagem, audio e TTS)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from app.schemas.chat import ChatMessageResponse


class VisionAnalysisSchema(BaseModel):
    """Structured image analysis output."""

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
    """Audio speech-to-text transcription payload."""

    transcript: str
    language: str = "pt-BR"
    provider: str
    is_live_ai: bool


class AudioSynthesisRequest(BaseModel):
    """Request payload for standalone Text-to-Speech synthesis."""

    text: str = Field(..., min_length=1, max_length=800)
    language: str = Field(default="pt-BR", max_length=16)


class AudioSynthesisResponse(BaseModel):
    """Generated spoken audio metadata and download URL."""

    filename: str
    audio_url: str
    mime_type: str
    size_bytes: int
    provider: str
    voice: str
    is_spoken_audio: bool


class MultimodalChatResponse(BaseModel):
    """Combined response for image or audio turns processed through LangGraph."""

    chat: ChatMessageResponse
    vision_analysis: VisionAnalysisSchema | None = None
    transcription: TranscriptionSchema | None = None
    audio_response: AudioSynthesisResponse | None = None


class MultimodalCapabilitiesResponse(BaseModel):
    """Non-secret report of active multimodal capabilities and providers."""

    model_name: str
    gemini_api_key_configured: bool
    supports_text: bool
    supports_image_input: bool
    supports_audio_input: bool
    supports_native_audio_output: bool
    active_vision_provider: str
    active_stt_provider: str
    active_tts_provider: str
    allowed_image_extensions: list[str]
    allowed_audio_extensions: list[str]
    metadata: dict[str, Any] = Field(default_factory=dict)
