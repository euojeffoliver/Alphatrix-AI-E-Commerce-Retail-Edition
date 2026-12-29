"""Configuracoes > Personalizacao > Chat do site."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.routes.deps import audit_context, require_settings_admin
from app.services.site_chat import OFFER_MINUTES, READ_WAITS, save_site_chat_options, site_chat_options
from app.services.store_config_service import invalidate_store_settings_cache
from app.services.whatsapp_conversation import REPLY_WAITS

router = APIRouter(prefix="/api/v1/admin/website/chat", tags=["Website Chat"])


class SiteChatOptions(BaseModel):
    enabled: bool
    read_image: bool
    read_audio: bool
    read_wait: Literal[READ_WAITS]
    reply_wait: Literal[REPLY_WAITS]
    offer: bool
    offer_minutes: Literal[OFFER_MINUTES]


@router.get("")
def read_options(
    _user: User = Depends(require_settings_admin), db: Session = Depends(get_db)
) -> dict[str, Any]:
    return site_chat_options(db)


@router.put("")
def save_options(
    payload: SiteChatOptions,
    request: Request,
    user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    save_site_chat_options(db, options=payload.model_dump(), actor=user, audit=audit_context(request))
    invalidate_store_settings_cache(db)
    return site_chat_options(db)
