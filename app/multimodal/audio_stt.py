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
from app.services.ai_usage_service import metered_generate
from app.services.ai_functions import transcribe_openai
from app.services.llm_factory import classify_gemini_error, function_choice, provider_key

logger = logging.getLogger(__name__)


@dataclass
class TranscriptionResult:
    transcript: str
    language: str = "pt-BR"
    provider: str = "unknown"
    is_live_ai: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EmptyTranscriptionError(ExternalServiceError):
    """O provedor respondeu, mas nao havia fala no audio."""


class SpeechToTextProvider(Protocol):
    """O que um servico de transcricao precisa oferecer."""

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
    provider_name = "gemini_audio_stt"

    def __init__(self, *, settings: Settings | None = None, model: str | None = None) -> None:
        self.settings = settings or get_settings()
        self.model = model or self.settings.gemini_llm_model

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult:
        caps = get_model_capabilities(self.model)
        if not caps.supports_audio_input:
            raise DomainValidationError(
                f"O modelo '{self.model}' não entende áudio.",
                details={"model": self.model},
            )

        if not self.settings.is_gemini_configured or self.settings.google_api_key is None:
            raise ConfigurationError(
                "Erro de API KEY: Conecte a chave do Google em Configurações > IA > Chaves para transcrever áudios.",
                details={"env_var": "GOOGLE_API_KEY"},
            )

        try:
            # Remove parametros de codec (ex.: "audio/webm;codecs=opus" -> "audio/webm")
            clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
            client = genai.Client(api_key=self.settings.google_api_key.get_secret_value())
            response = metered_generate(
                client,
                agent="audio",
                model=self.model,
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
                raise EmptyTranscriptionError("Não foi possível entender o áudio.")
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
                model_name=self.model,
            ) from exc


class OpenAISpeechToTextProvider:
    """Transcricao pela OpenAI."""

    provider_name = "openai_audio_stt"

    def __init__(self, *, settings: Settings, model: str) -> None:
        self.settings = settings
        self.model = model

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult:
        clean_mime = (mime_type or "audio/webm").split(";")[0].strip().lower()
        try:
            transcript = transcribe_openai(
                self.settings,
                model=self.model,
                audio=audio_bytes,
                mime_type=clean_mime,
                language=language,
            )
        except Exception as exc:
            raise classify_gemini_error(
                exc, context="transcrever o áudio", model_name=self.model
            ) from exc
        if not transcript:
            raise EmptyTranscriptionError("Não foi possível entender o áudio.")
        return TranscriptionResult(
            transcript=transcript, language=language, provider=self.provider_name, is_live_ai=True
        )


def build_speech_to_text(
    settings: Settings, choice: tuple[str, str] | None = None
) -> SpeechToTextProvider | None:
    """Transcritor da empresa escolhida no painel, ou None sem a chave dela."""
    provider, model = choice or function_choice(settings, "audio")
    if provider_key(settings, provider) is None:
        return None
    if provider == "openai":
        return OpenAISpeechToTextProvider(settings=settings, model=model)
    return GeminiSpeechToTextProvider(settings=settings, model=model)


class FallbackSpeechToTextProvider:
    """Usado sem chave de IA. Nao inventa o que foi dito: aceita uma transcricao pronta ou avisa que falta a chave."""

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
                "Falta a chave do Google para ouvir áudios. Conecte em Configurações > IA.",
                details={"env_var": "GOOGLE_API_KEY"},
            )
        return TranscriptionResult(
            transcript=cleaned,
            language=language,
            provider=self.provider_name,
            is_live_ai=False,
        )
