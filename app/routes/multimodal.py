"""Rotas multimodais: chat com imagem, chat com audio, sintese TTS e download de WAV."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.schemas.multimodal import (
    AudioSynthesisRequest,
    AudioSynthesisResponse,
    MultimodalCapabilitiesResponse,
    MultimodalChatResponse,
)
from app.services.multimodal_service import MultimodalService
from app.services.rbac_service import is_panel_role
from app.services.security import verify_signed_asset_params
from app.services.upload_security import read_upload_bounded

router = APIRouter(prefix="/api/v1", tags=["Multimodal (Vision, Audio STT & TTS)"])


def get_multimodal_service(request: Request) -> MultimodalService:
    """Return MultimodalService bound to the active FastAPI application state."""
    return request.app.state.multimodal_service


def _sync_cart_cookie(response: Response, cart_token: str | None, settings: Settings) -> None:
    if not cart_token:
        return
    response.headers[CART_HEADER_NAME] = cart_token
    response.set_cookie(
        key=CART_COOKIE_NAME,
        value=cart_token,
        max_age=settings.session_max_age_seconds * 7,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )


@router.get(
    "/multimodal/capabilities",
    response_model=MultimodalCapabilitiesResponse,
    summary="Inspect configured model multimodal support and active providers",
)
def get_multimodal_capabilities(
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> MultimodalCapabilitiesResponse:
    return mm_service.get_capabilities_report()


@router.post(
    "/chat/image",
    response_model=MultimodalChatResponse,
    summary="Upload product image for visual analysis and multi-agent catalog matching",
)
async def send_image_chat(
    response: Response,
    file: UploadFile = File(..., description="Product photo (PNG, JPG, JPEG, WEBP)"),
    caption: str | None = Form(default=None, max_length=500),
    session_id: str | None = Form(default=None, max_length=128),
    channel: str = Form(default="web_whatsapp_sim", max_length=40),
    include_audio_response: bool = Form(default=False),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> MultimodalChatResponse:
    safe_channel = channel.strip() if channel.strip() in {"web_whatsapp_sim", "web"} else "web_whatsapp_sim"
    content = await read_upload_bounded(file, max_bytes=settings.max_upload_size_bytes)
    result = await run_in_threadpool(
        mm_service.process_image_message,
        db,
        filename=file.filename or "upload.png",
        content=content,
        caption=caption,
        session_id=session_id,
        channel=safe_channel,
        user=current_user,
        cart_token=cart_token,
        include_audio_response=include_audio_response,
    )
    _sync_cart_cookie(response, result.chat.cart_token, settings)
    return result


@router.post(
    "/chat/audio",
    response_model=MultimodalChatResponse,
    summary="Upload voice message for transcription and multi-agent text (or optional audio) reply",
)
async def send_audio_chat(
    response: Response,
    file: UploadFile = File(..., description="Audio recording (WAV, MP3, OGG, WEBM, M4A, MP4)"),
    session_id: str | None = Form(default=None, max_length=128),
    channel: str = Form(default="web_whatsapp_sim", max_length=40),
    transcript_hint: str | None = Form(default=None, max_length=1000),
    include_audio_response: bool = Form(default=False),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> MultimodalChatResponse:
    safe_channel = channel.strip() if channel.strip() in {"web_whatsapp_sim", "web"} else "web_whatsapp_sim"
    content = await read_upload_bounded(file, max_bytes=settings.max_upload_size_bytes)
    result = await run_in_threadpool(
        mm_service.process_audio_message,
        db,
        filename=file.filename or "voice.wav",
        content=content,
        session_id=session_id,
        channel=safe_channel,
        transcript_hint=transcript_hint,
        user=current_user,
        cart_token=cart_token,
        include_audio_response=include_audio_response,
    )
    _sync_cart_cookie(response, result.chat.cart_token, settings)
    return result


@router.post(
    "/multimodal/tts",
    response_model=AudioSynthesisResponse,
    summary="Synthesize spoken audio response from text (provider-agnostic TTS)",
)
def synthesize_tts(
    payload: AudioSynthesisRequest,
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> AudioSynthesisResponse:
    return mm_service.synthesize_speech(text=payload.text, language=payload.language)


@router.get(
    "/multimodal/audio/{filename}",
    summary="Download generated TTS audio response safely (requires valid HMAC signature or panel session)",
)
def download_audio(
    filename: str,
    exp: int | None = Query(default=None),
    sig: str | None = Query(default=None),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> FileResponse:
    has_panel_auth = current_user is not None and is_panel_role(current_user.role)
    has_sig = verify_signed_asset_params(
        asset_name=filename,
        exp=exp,
        sig=sig,
        settings=settings,
    )
    if not (has_panel_auth or has_sig):
        # Valida extensao/formato seguro antes do gate para evitar sondagem de arquivos arbitrarios
        mm_service.validate_audio_filename(filename)
        raise AuthenticationError("Assinatura temporária inválida ou sessão ausente para download do áudio.")
    file_path = mm_service.resolve_audio_download_path(filename)
    return FileResponse(path=str(file_path), media_type="audio/wav", filename=file_path.name)
