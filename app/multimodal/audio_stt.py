"""Transcricao de audio (STT) via Gemini com interface desacoplada de provedor."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from google import genai
from google.genai import types as genai_types

from app.config import Settings, get_settings
from app.exceptions import ConfigurationError, DomainValidationError, ExternalServiceError
from app.multimodal.capabilities import get_model_capabilities
from app.services.llm_factory import classify_gemini_error

logger = logging.getLogger(__name__)


@dataclass
class TranscriptionResult:
    """Normalized transcription output decoupled from any specific voice provider."""

    transcript: str
    language: str = "pt-BR"
    provider: str = "unknown"
    is_live_ai: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SpeechToTextProvider(Protocol):
    """Provider-agnostic interface for audio transcription so STT engines can be swapped cleanly."""

    provider_name: str

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult: ...


class GeminiSpeechToTextProvider:
    """Audio transcription using the official google-genai SDK when model supports audio input."""

    provider_name = "gemini_audio_stt"

    def __init__(self, *, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult:
        caps = get_model_capabilities(self.settings.gemini_llm_model)
        if not caps.supports_audio_input:
            raise DomainValidationError(
                f"Configured model '{self.settings.gemini_llm_model}' does not support audio input.",
                details={"model": self.settings.gemini_llm_model},
            )

        if not self.settings.is_gemini_configured or self.settings.google_api_key is None:
            raise ConfigurationError(
                "Erro de API KEY: GOOGLE_API_KEY is required for live Gemini audio transcription.",
                details={"env_var": "GOOGLE_API_KEY"},
            )

        try:
            # Remove parametros de codec (ex.: "audio/webm;codecs=opus" -> "audio/webm")
            clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
            client = genai.Client(api_key=self.settings.google_api_key.get_secret_value())
            response = client.models.generate_content(
                model=self.settings.gemini_llm_model,
                contents=[
                    (
                        f"Transcreva fielmente o áudio a seguir em {language}. "
                        "Retorne APENAS o texto transcrito, sem comentários adicionais."
                    ),
                    genai_types.Part.from_bytes(data=audio_bytes, mime_type=clean_mime),
                ],
            )
            transcript = (getattr(response, "text", None) or "").strip()
            if not transcript:
                raise ExternalServiceError("Gemini returned an empty audio transcription")
            return TranscriptionResult(
                transcript=transcript,
                language=language,
                provider=self.provider_name,
                is_live_ai=True,
            )
        except (ConfigurationError, DomainValidationError, ExternalServiceError):
            raise
        except Exception as exc:
            logger.exception("Gemini STT transcription failed")
            raise classify_gemini_error(
                exc,
                context="transcrever áudio com Gemini",
                model_name=self.settings.gemini_llm_model,
            ) from exc


class FallbackSpeechToTextProvider:
    """Fallback local usado apenas quando GOOGLE_API_KEY nao esta configurada.

    Nunca inventa transcricoes: aceita um `transcript_hint` explicito (util para testes
    e acessibilidade) ou retorna ConfigurationError pedindo a configuracao da chave.
    """

    provider_name = "offline_transcript_hint"

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult:
        cleaned = (transcript_hint or "").strip()
        if not cleaned:
            raise ConfigurationError(
                "GOOGLE_API_KEY is not configured for live audio transcription. "
                "Set GOOGLE_API_KEY in .env or provide an explicit transcript_hint for local testing.",
                details={"env_var": "GOOGLE_API_KEY"},
            )
        return TranscriptionResult(
            transcript=cleaned,
            language=language,
            provider=self.provider_name,
            is_live_ai=False,
        )
