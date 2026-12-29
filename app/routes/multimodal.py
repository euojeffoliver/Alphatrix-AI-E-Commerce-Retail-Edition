"""Rotas multimodais: chat com foto e chat com audio. A resposta e sempre em texto."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import DomainValidationError
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
    require_site_chat,
)
from app.schemas.multimodal import (
    ChatTurnPart,
    ChatTurnResponse,
    MultimodalCapabilitiesResponse,
    MultimodalChatResponse,
)
from app.services.joined_message import MAX_MEDIA
from app.services.multimodal_service import MultimodalService
from app.services.site_chat_turn import answer_site_turn
from app.services.upload_security import read_upload_bounded

router = APIRouter(prefix="/api/v1", tags=["Multimodal (Vision & Audio STT)"])

_TURN_PARTS = TypeAdapter(Annotated[list[ChatTurnPart], Field(min_length=1, max_length=30)])
_MAX_TURN_CHARS = 4000


def get_multimodal_service(request: Request) -> MultimodalService:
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


@router.get("/multimodal/capabilities", response_model=MultimodalCapabilitiesResponse)
def get_multimodal_capabilities(
    mm_service: MultimodalService = Depends(get_multimodal_service),
) -> MultimodalCapabilitiesResponse:
    return mm_service.get_capabilities_report()


@router.post(
    "/chat/image",
    response_model=MultimodalChatResponse,
    dependencies=[Depends(require_site_chat("read_image"))],
)
async def send_image_chat(
    response: Response,
    file: UploadFile = File(..., description="Product photo (PNG, JPG, JPEG, WEBP)"),
    caption: str | None = Form(default=None, max_length=500),
    session_id: str | None = Form(default=None, max_length=128),
    channel: str = Form(default="web_whatsapp_sim", max_length=40),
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
    )
    _sync_cart_cookie(response, result.chat.cart_token, settings)
    return result


@router.post(
    "/chat/audio",
    response_model=MultimodalChatResponse,
    dependencies=[Depends(require_site_chat("read_audio"))],
)
async def send_audio_chat(
    response: Response,
    file: UploadFile = File(..., description="Audio recording (WAV, MP3, OGG, WEBM, M4A, MP4)"),
    session_id: str | None = Form(default=None, max_length=128),
    channel: str = Form(default="web_whatsapp_sim", max_length=40),
    transcript_hint: str | None = Form(default=None, max_length=1000),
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
    )
    _sync_cart_cookie(response, result.chat.cart_token, settings)
    return result


def _turn_parts(raw: str) -> list[ChatTurnPart]:
    try:
        parts = _TURN_PARTS.validate_json(raw)
    except ValidationError as exc:
        raise DomainValidationError("Mensagem inválida. Atualize a página.") from exc
    if not any(part.text.strip() or part.kind != "text" for part in parts):
        raise DomainValidationError("Escreva sua mensagem.")
    if sum(len(part.text) for part in parts) > _MAX_TURN_CHARS:
        raise DomainValidationError("Mensagem longa demais. Envie em partes menores.")
    return parts


@router.post("/chat/turn", response_model=ChatTurnResponse, dependencies=[Depends(require_site_chat())])
async def send_chat_turn(
    request: Request,
    response: Response,
    parts: str = Form(..., max_length=20_000, description="JSON list of parts, in the order they were sent"),
    files: list[UploadFile] = File(default=[], description="Photos and recordings, in the same order"),
    session_id: str | None = Form(default=None, max_length=128),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> ChatTurnResponse:
    clean = _turn_parts(parts)
    if len(files) > sum(MAX_MEDIA.values()):
        raise DomainValidationError("São muitos arquivos de uma vez. Envie em partes menores.")
    contents: list[tuple[str, bytes]] = []
    left = settings.max_upload_size_bytes
    for file in files:
        content = await read_upload_bounded(file, max_bytes=left)
        left -= len(content)
        contents.append((file.filename or "arquivo", content))
    result = await run_in_threadpool(
        answer_site_turn,
        request.app,
        db,
        parts=clean,
        files=contents,
        session_id=session_id,
        user=current_user,
        cart_token=cart_token,
    )
    _sync_cart_cookie(response, result.chat.cart_token, settings)
    return result
