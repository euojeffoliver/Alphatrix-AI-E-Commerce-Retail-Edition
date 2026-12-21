"""Servico multimodal que conecta visao, transcricao e sintese de voz aos agentes."""

from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.models import User
from app.exceptions import ConfigurationError, DomainValidationError, ResourceNotFoundError
from app.multimodal.audio_stt import (
    FallbackSpeechToTextProvider,
    GeminiSpeechToTextProvider,
    SpeechToTextProvider,
)
from app.multimodal.audio_tts import LocalTextToSpeechProvider, TextToSpeechProvider
from app.multimodal.capabilities import (
    ALLOWED_AUDIO_EXTENSIONS,
    ALLOWED_IMAGE_EXTENSIONS,
    get_model_capabilities,
    sanitize_media_filename,
    validate_audio_upload,
    validate_image_upload,
)
from app.services.security import create_signed_asset_params
from app.multimodal.vision import (
    GeminiVisionProvider,
    OfflineMetadataVisionProvider,
    VisionProvider,
)
from app.schemas.multimodal import (
    AudioSynthesisResponse,
    MultimodalCapabilitiesResponse,
    MultimodalChatResponse,
    TranscriptionSchema,
    VisionAnalysisSchema,
)
from app.agents.chat_service import ChannelEnvelope, ChatService

logger = logging.getLogger(__name__)


class MultimodalService:
    """Provider-agnostic multimodal facade bridging uploads, Gemini Vision/STT, TTS, and ChatService."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        chat_service: ChatService,
        vision_provider: VisionProvider | None = None,
        stt_provider: SpeechToTextProvider | None = None,
        tts_provider: TextToSpeechProvider | None = None,
        allow_offline_fallback: bool = False,
    ) -> None:
        self.settings = settings or get_settings()
        self.chat_service = chat_service
        self._vision_override = vision_provider
        self._stt_override = stt_provider
        self._tts_provider: TextToSpeechProvider = tts_provider or LocalTextToSpeechProvider()
        self._allow_offline_fallback = allow_offline_fallback

    def _resolve_vision_provider(self) -> VisionProvider:
        if self._vision_override is not None:
            return self._vision_override
        if self.settings.is_gemini_configured:
            return GeminiVisionProvider(settings=self.settings)
        if self._allow_offline_fallback:
            return OfflineMetadataVisionProvider()
        raise ConfigurationError(
            "Erro de API KEY: GOOGLE_API_KEY não está configurada ou é inválida no arquivo .env. "
            "Configure uma chave válida do Gemini para analisar imagens.",
            details={"env_var": "GOOGLE_API_KEY", "scope": "multimodal_vision"},
        )

    def _resolve_stt_provider(self) -> SpeechToTextProvider:
        if self._stt_override is not None:
            return self._stt_override
        if self.settings.is_gemini_configured:
            return GeminiSpeechToTextProvider(settings=self.settings)
        if self._allow_offline_fallback:
            return FallbackSpeechToTextProvider()
        raise ConfigurationError(
            "Erro de API KEY: GOOGLE_API_KEY não está configurada ou é inválida no arquivo .env. "
            "Configure uma chave válida do Gemini para transcrever áudios.",
            details={"env_var": "GOOGLE_API_KEY", "scope": "multimodal_audio"},
        )

    def _store_upload(self, *, original_filename: str, content: bytes, prefix: str, ext: str) -> Path:
        self.settings.ensure_directories()
        safe = sanitize_media_filename(original_filename, fallback_ext=ext)
        unique_name = f"{prefix}_{secrets.token_hex(6)}_{safe}"
        target = (self.settings.resolved_uploads_dir / unique_name).resolve()
        uploads_root = self.settings.resolved_uploads_dir.resolve()
        if uploads_root not in target.parents:
            raise DomainValidationError("Invalid upload path")
        target.write_bytes(content)
        return target

    def synthesize_speech(
        self, *, text: str, language: str = "pt-BR"
    ) -> AudioSynthesisResponse:
        """Synthesize spoken WAV audio using the configured provider-agnostic TTS backend."""
        self.settings.ensure_directories()
        prune_expired_uploads_throttled(self.settings.resolved_uploads_dir)
        result = self._tts_provider.synthesize(
            text=text,
            output_dir=self.settings.resolved_uploads_dir,
            language=language,
        )
        exp, sig = create_signed_asset_params(
            asset_name=result.filename,
            settings=self.settings,
            ttl_seconds=1800,
        )
        return AudioSynthesisResponse(
            filename=result.filename,
            audio_url=f"/api/v1/multimodal/audio/{result.filename}?exp={exp}&sig={sig}",
            mime_type=result.mime_type,
            size_bytes=result.size_bytes,
            provider=result.provider,
            voice=result.voice,
            is_spoken_audio=result.is_spoken_audio,
        )

    def process_image_message(
        self,
        db: Session,
        *,
        filename: str,
        content: bytes,
        caption: str | None = None,
        session_id: str | None = None,
        channel: str = "web_whatsapp_sim",
        user: User | None = None,
        cart_token: str | None = None,
        include_audio_response: bool = False,
    ) -> MultimodalChatResponse:
        """Validate uploaded image, analyze visually, route to Product Agent, and optionally synthesize TTS."""
        mime_type = validate_image_upload(
            filename=filename,
            content=content,
            max_size_bytes=self.settings.max_upload_size_bytes,
        )
        saved_path = self._store_upload(
            original_filename=filename,
            content=content,
            prefix="img",
            ext=Path(filename).suffix.lower() or ".png",
        )

        vision_provider = self._resolve_vision_provider()
        vision_result = vision_provider.analyze_image(
            image_bytes=content,
            mime_type=mime_type,
            user_caption=caption,
        )

        if vision_result.image_kind == "greeting":
            prompt_text = (caption or "").strip() or (
                vision_result.summary or "Imagem de saudação enviada pelo cliente"
            )
        else:
            prompt_text = (caption or "").strip() or (
                f"Identifique produtos semelhantes no catálogo com base nesta imagem: "
                f"{vision_result.detected_keywords or vision_result.summary}"
            )

        envelope = ChannelEnvelope(
            text=prompt_text,
            session_id=session_id,
            channel=channel,
            modality="image",
            media_path=str(saved_path),
            media_context=vision_result.to_dict(),
        )
        chat_resp = self.chat_service.process_message(
            db,
            envelope=envelope,
            user=user,
            cart_token=cart_token,
        )

        audio_resp = (
            self.synthesize_speech(text=chat_resp.response)
            if include_audio_response
            else None
        )

        return MultimodalChatResponse(
            chat=chat_resp,
            vision_analysis=VisionAnalysisSchema(**vision_result.to_dict()),
            transcription=None,
            audio_response=audio_resp,
        )

    def process_audio_message(
        self,
        db: Session,
        *,
        filename: str,
        content: bytes,
        session_id: str | None = None,
        channel: str = "web_whatsapp_sim",
        transcript_hint: str | None = None,
        user: User | None = None,
        cart_token: str | None = None,
        include_audio_response: bool = True,
    ) -> MultimodalChatResponse:
        """Validate uploaded audio, transcribe via STT provider, route to LangGraph, and synthesize TTS."""
        mime_type = validate_audio_upload(
            filename=filename,
            content=content,
            max_size_bytes=self.settings.max_upload_size_bytes,
        )
        saved_path = self._store_upload(
            original_filename=filename,
            content=content,
            prefix="aud",
            ext=Path(filename).suffix.lower() or ".wav",
        )

        stt_provider = self._resolve_stt_provider()
        stt_result = stt_provider.transcribe(
            audio_bytes=content,
            mime_type=mime_type,
            language="pt-BR",
            transcript_hint=transcript_hint,
        )

        envelope = ChannelEnvelope(
            text=stt_result.transcript,
            session_id=session_id,
            channel=channel,
            modality="audio",
            media_path=str(saved_path),
            media_context=stt_result.to_dict(),
        )
        chat_resp = self.chat_service.process_message(
            db,
            envelope=envelope,
            user=user,
            cart_token=cart_token,
        )

        audio_resp = (
            self.synthesize_speech(text=chat_resp.response)
            if include_audio_response
            else None
        )

        return MultimodalChatResponse(
            chat=chat_resp,
            vision_analysis=None,
            transcription=TranscriptionSchema(**stt_result.to_dict()),
            audio_response=audio_resp,
        )

    def validate_audio_filename(self, filename: str) -> None:
        """Valida formato e extensao segura do arquivo de audio antes de checar existencia."""
        if not filename or Path(filename).name != filename or ".." in filename:
            raise DomainValidationError("Invalid audio filename")
        if Path(filename).suffix.lower() not in {".wav", ".mp3", ".ogg"}:
            raise DomainValidationError("Unsupported audio download format")

    def resolve_audio_download_path(self, filename: str) -> Path:
        """Safely resolve a generated audio filename inside `uploads_dir` preventing path traversal."""
        self.validate_audio_filename(filename)

        uploads_root = self.settings.resolved_uploads_dir.resolve()
        candidate = (uploads_root / filename).resolve()
        if uploads_root not in candidate.parents or not candidate.exists():
            raise ResourceNotFoundError(
                f"Audio file '{filename}' not found", details={"filename": filename}
            )
        return candidate

    def get_capabilities_report(self) -> MultimodalCapabilitiesResponse:
        """Return non-secret modality support matrix and active provider identifiers."""
        caps = get_model_capabilities(self.settings.gemini_llm_model)
        return MultimodalCapabilitiesResponse(
            model_name=caps.model_name,
            gemini_api_key_configured=self.settings.is_gemini_configured,
            supports_text=caps.supports_text,
            supports_image_input=caps.supports_image_input,
            supports_audio_input=caps.supports_audio_input,
            supports_native_audio_output=caps.supports_native_audio_output,
            active_vision_provider=self._resolve_vision_provider().provider_name,
            active_stt_provider=self._resolve_stt_provider().provider_name,
            active_tts_provider=self._tts_provider.provider_name,
            allowed_image_extensions=sorted(ALLOWED_IMAGE_EXTENSIONS.keys()),
            allowed_audio_extensions=sorted(ALLOWED_AUDIO_EXTENSIONS.keys()),
        )


_LAST_PRUNE_MONO: float = 0.0


def prune_expired_uploads(uploads_dir: Path, *, max_age_seconds: int = 86400) -> int:
    """Remove arquivos temporarios e WAVs gerados em uploads/ acima do TTL."""
    if not uploads_dir.exists() or not uploads_dir.is_dir():
        return 0
    cutoff = time.time() - max(60, max_age_seconds)
    removed = 0
    for item in uploads_dir.iterdir():
        if not item.is_file() or item.name.startswith("."):
            continue
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def prune_expired_uploads_throttled(
    uploads_dir: Path,
    *,
    max_age_seconds: int = 86400,
    min_interval_seconds: float = 900.0,
) -> int:
    """Executa limpeza TTL em uploads/ no maximo uma vez a cada intervalo configurado."""
    global _LAST_PRUNE_MONO
    now_m = time.monotonic()
    if now_m - _LAST_PRUNE_MONO < min_interval_seconds:
        return 0
    _LAST_PRUNE_MONO = now_m
    return prune_expired_uploads(uploads_dir, max_age_seconds=max_age_seconds)
