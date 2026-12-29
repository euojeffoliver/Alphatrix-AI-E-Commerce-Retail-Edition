"""Servico multimodal que leva foto e audio do cliente, ja entendidos, aos agentes. A resposta e sempre em texto."""

from __future__ import annotations

import logging
import secrets
import time
from pathlib import Path

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.models import User
from app.exceptions import DomainValidationError
from app.multimodal.audio_stt import (
    FallbackSpeechToTextProvider,
    build_speech_to_text,
    SpeechToTextProvider,
    TranscriptionResult,
)
from app.multimodal.capabilities import (
    ALLOWED_AUDIO_EXTENSIONS,
    ALLOWED_IMAGE_EXTENSIONS,
    get_model_capabilities,
    sanitize_media_filename,
    validate_audio_upload,
    validate_image_upload,
)
from app.services.ai_quality_service import recorded_turn
from app.services.llm_factory import (
    chat_choice,
    function_choice,
    is_chat_configured,
    missing_key_error,
)
from app.multimodal.vision import (
    GeminiVisionProvider,
    OfflineMetadataVisionProvider,
    VisionAnalysisResult,
    VisionProvider,
)
from app.schemas.multimodal import (
    MultimodalCapabilitiesResponse,
    MultimodalChatResponse,
    TranscriptionSchema,
    VisionAnalysisSchema,
)
from app.agents.chat_channels import ChannelEnvelope
from app.agents.chat_service import ChatService

logger = logging.getLogger(__name__)


class MultimodalService:
    """Recebe foto e audio, transforma em texto e entrega para o chat."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        chat_service: ChatService,
        vision_provider: VisionProvider | None = None,
        stt_provider: SpeechToTextProvider | None = None,
        allow_offline_fallback: bool = False,
    ) -> None:
        self.settings = settings or get_settings()
        self.chat_service = chat_service
        self._vision_override = vision_provider
        self._stt_override = stt_provider
        self._allow_offline_fallback = allow_offline_fallback

    def _resolve_vision_provider(self) -> VisionProvider:
        if self._vision_override is not None:
            return self._vision_override
        if is_chat_configured(self.settings, "visao"):
            return GeminiVisionProvider(settings=self.settings)
        if self._allow_offline_fallback:
            return OfflineMetadataVisionProvider()
        provider = chat_choice(self.settings, "visao")[0]
        raise missing_key_error(provider, "analisar imagens", scope="multimodal_vision")

    def _resolve_stt_provider(self) -> SpeechToTextProvider:
        if self._stt_override is not None:
            return self._stt_override
        live = build_speech_to_text(self.settings)
        if live is not None:
            return live
        if self._allow_offline_fallback:
            return FallbackSpeechToTextProvider()
        provider = function_choice(self.settings, "audio")[0]
        raise missing_key_error(provider, "transcrever áudios", scope="multimodal_audio")

    def _store_upload(self, *, original_filename: str, content: bytes, prefix: str, ext: str) -> Path:
        self.settings.ensure_directories()
        prune_expired_uploads_throttled(self.settings.resolved_uploads_dir)
        safe = sanitize_media_filename(original_filename, fallback_ext=ext)
        unique_name = f"{prefix}_{secrets.token_hex(6)}_{safe}"
        target = (self.settings.resolved_uploads_dir / unique_name).resolve()
        uploads_root = self.settings.resolved_uploads_dir.resolve()
        if uploads_root not in target.parents:
            raise DomainValidationError("Arquivo inválido.")
        target.write_bytes(content)
        return target

    def read_image(self, *, filename: str, content: bytes, caption: str | None = None) -> VisionAnalysisResult:
        """Confere a foto e devolve o que a IA viu nela."""
        mime_type = validate_image_upload(
            filename=filename, content=content, max_size_bytes=self.settings.max_upload_size_bytes
        )
        return self._resolve_vision_provider().analyze_image(
            image_bytes=content, mime_type=mime_type, user_caption=caption
        )

    def read_audio(
        self, *, filename: str, content: bytes, transcript_hint: str | None = None
    ) -> TranscriptionResult:
        """Confere o audio e devolve o que foi dito."""
        mime_type = validate_audio_upload(
            filename=filename, content=content, max_size_bytes=self.settings.max_upload_size_bytes
        )
        return self._resolve_stt_provider().transcribe(
            audio_bytes=content, mime_type=mime_type, language="pt-BR", transcript_hint=transcript_hint
        )

    @staticmethod
    def image_question(result: VisionAnalysisResult, caption: str | None) -> str:
        """O pedido do cliente: a legenda ou, sem ela, a busca pelo que aparece na foto."""
        if text := (caption or "").strip():
            return text
        if result.image_kind == "greeting":
            return result.summary or "Imagem de saudação enviada pelo cliente"
        return (
            "Identifique produtos semelhantes no catálogo com base nesta imagem: "
            f"{result.detected_keywords or result.summary}"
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
    ) -> MultimodalChatResponse:
        validate_image_upload(
            filename=filename, content=content, max_size_bytes=self.settings.max_upload_size_bytes
        )
        saved_path = self._store_upload(
            original_filename=filename,
            content=content,
            prefix="img",
            ext=Path(filename).suffix.lower() or ".png",
        )

        with recorded_turn(conversation_id=session_id, channel=channel) as replies:
            vision_result = self.read_image(filename=filename, content=content, caption=caption)
            envelope = ChannelEnvelope(
                text=self.image_question(vision_result, caption),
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
            replies.append(chat_resp)

        return MultimodalChatResponse(
            chat=chat_resp,
            vision_analysis=VisionAnalysisSchema(**vision_result.to_dict()),
            transcription=None,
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
    ) -> MultimodalChatResponse:
        validate_audio_upload(
            filename=filename, content=content, max_size_bytes=self.settings.max_upload_size_bytes
        )
        saved_path = self._store_upload(
            original_filename=filename,
            content=content,
            prefix="aud",
            ext=Path(filename).suffix.lower() or ".wav",
        )

        with recorded_turn(conversation_id=session_id, channel=channel) as replies:
            stt_result = self.read_audio(filename=filename, content=content, transcript_hint=transcript_hint)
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
            replies.append(chat_resp)

        return MultimodalChatResponse(
            chat=chat_resp,
            vision_analysis=None,
            transcription=TranscriptionSchema(**stt_result.to_dict()),
        )

    def get_capabilities_report(self) -> MultimodalCapabilitiesResponse:
        caps = get_model_capabilities(self.settings.gemini_llm_model)
        return MultimodalCapabilitiesResponse(
            model_name=caps.model_name,
            gemini_api_key_configured=self.settings.is_gemini_configured,
            supports_text=caps.supports_text,
            supports_image_input=caps.supports_image_input,
            supports_audio_input=caps.supports_audio_input,
            active_vision_provider=self._resolve_vision_provider().provider_name,
            active_stt_provider=self._resolve_stt_provider().provider_name,
            allowed_image_extensions=sorted(ALLOWED_IMAGE_EXTENSIONS.keys()),
            allowed_audio_extensions=sorted(ALLOWED_AUDIO_EXTENSIONS.keys()),
        )


_LAST_PRUNE_MONO: float = 0.0


def prune_expired_uploads(uploads_dir: Path, *, max_age_seconds: int = 86400) -> int:
    """Remove as fotos e os audios guardados em uploads/ acima do TTL."""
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
