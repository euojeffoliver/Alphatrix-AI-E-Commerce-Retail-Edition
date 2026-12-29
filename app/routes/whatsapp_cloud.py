"""Tela da API oficial do WhatsApp. So administrador, com 2FA."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import DomainValidationError
from app.routes.deps import (
    audit_context,
    get_app_settings,
    require_fresh_second_factor,
    require_settings_admin,
)
from app.routes.orders import _canonical_base_url
from app.schemas.whatsapp import ConversationOptions
from app.services import whatsapp_cloud_service as cloud
from app.services.staff_notifications import with_store_header
from app.services.whatsapp_conversation import conversation_options, save_cloud_conversation_options

router = APIRouter(prefix="/api/v1/admin/integrations/whatsapp-cloud", tags=["WhatsApp Cloud API"])

_CODE = Field(..., min_length=6, max_length=32)


class ConnectRequest(BaseModel):
    token: SecretStr = Field(..., min_length=20, max_length=1000)
    app_secret: SecretStr = Field(..., min_length=16, max_length=200)
    phone_number_id: str = Field(..., pattern=r"^\d{5,30}$")
    waba_id: str = Field(..., pattern=r"^\d{5,30}$")
    code: str = _CODE

    @field_validator("token", "app_secret")
    @classmethod
    def _single_word(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw.isascii() or any(ch.isspace() for ch in raw):
            raise ValueError("Cole o valor sem espaços.")
        return SecretStr(raw)


class EnabledRequest(BaseModel):
    enabled: bool
    code: str | None = Field(default=None, min_length=6, max_length=32)


class NoticesRequest(BaseModel):
    notices_channel: Literal["wuzapi", "meta"]
    template_name: str = Field(default="", max_length=512)
    template_language: str = Field(default="pt_BR", pattern=r"^[a-z]{2,3}(_[A-Z]{2})?$")


class TestRequest(BaseModel):
    phone: str = Field(..., min_length=8, max_length=32)


def _status(request: Request, db: Session, settings: Settings) -> dict[str, Any]:
    return {
        **cloud.cloud_status(db, settings, base_url=_canonical_base_url(request, settings)),
        "conversation": conversation_options(db, "meta_whatsapp"),
    }


@router.get("")
def get_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return _status(request, db, settings)


@router.put("")
def connect(
    payload: ConnectRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="whatsapp_cloud.connect_2fa_failed"
    )
    cloud.connect_cloud(
        db,
        settings,
        token=payload.token.get_secret_value(),
        app_secret=payload.app_secret.get_secret_value(),
        phone_number_id=payload.phone_number_id,
        waba_id=payload.waba_id,
        actor=user,
        audit=audit_context(request),
        transport=getattr(request.app.state, "meta_whatsapp_transport", None),
    )
    return _status(request, db, settings)


@router.post("/enabled")
def set_enabled(
    payload: EnabledRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    if payload.enabled:
        require_fresh_second_factor(
            request,
            db,
            settings,
            user,
            payload.code or "",
            failed_action="whatsapp_cloud.enable_2fa_failed",
        )
    cloud.update_cloud_options(
        db, settings, {"enabled": payload.enabled}, actor=user, audit=audit_context(request)
    )
    return _status(request, db, settings)


@router.put("/notices")
def save_notices(
    payload: NoticesRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    name = payload.template_name.strip()
    if not cloud.valid_template_name(name):
        raise DomainValidationError(
            "O nome do modelo só pode ter letras minúsculas sem acento, números e _."
        )
    cloud.update_cloud_options(
        db,
        settings,
        {**payload.model_dump(), "template_name": name},
        actor=user,
        audit=audit_context(request),
    )
    return _status(request, db, settings)


@router.put("/conversation")
def save_conversation(
    payload: ConversationOptions,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    save_cloud_conversation_options(db, options=payload.model_dump(), actor=user, audit=audit_context(request))
    return _status(request, db, settings)


@router.post("/test")
def send_test(
    payload: TestRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    if not cloud.is_cloud_connected(db, settings):
        raise DomainValidationError("Conecte e ligue a API oficial antes de testar.")
    sender = cloud.build_cloud_sender(
        db, settings, transport=getattr(request.app.state, "meta_whatsapp_transport", None)
    )
    body = with_store_header(db, "Teste da API oficial do WhatsApp.", settings=settings)
    sender.send_text_message(phone=payload.phone, body=body)
    return {"sent": True}
