"""Rotas administrativas do modulo Website (identidade, logotipo, favicon e temas fixos protegidos por 2FA)."""

from __future__ import annotations

import time
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.core.storage.base import ObjectStorage
from app.database.models import User
from app.database.session import get_db
from app.routes.deps import (
    WEBSITE_2FA_COOKIE_NAME,
    current_session_jti,
    extract_website_stepup_token,
    get_app_settings,
    is_website_stepup_unlocked,
    require_fresh_second_factor,
    require_permission,
    require_website_stepup_2fa,
)
from app.services import website_branding_service
from app.services.security import compute_auth_version, create_stepup_token, revoke_session_token
from app.services.upload_security import read_upload_bounded

router = APIRouter(
    prefix="/api/v1/admin/website/branding",
    tags=["Website Branding & Identity (2FA Protected)"],
)


class WebsiteUnlock2FARequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)


class WebsiteBusinessHours(BaseModel):
    mon_fri: str | None = Field(default=None, max_length=40)
    saturday: str | None = Field(default=None, max_length=40)
    sunday: str | None = Field(default=None, max_length=40)
    closed_dates: list[date] | None = Field(default=None, max_length=366)
    delivery_days: str | None = Field(default=None, max_length=3)
    support_phone: str | None = Field(default=None, max_length=20)
    support_email: str | None = Field(default=None, max_length=120)


class WebsiteIdentityUpdateRequest(BaseModel):
    store_name: str = Field(..., min_length=2, max_length=120)
    tagline: str = Field(..., min_length=2, max_length=200)
    legal_name: str | None = Field(default=None, max_length=200)
    address: str | None = Field(default=None, max_length=500)
    support_channels: str | None = Field(default=None, max_length=500)
    hero_title: str | None = Field(default=None, max_length=120)
    postal_code: str | None = Field(default=None, max_length=12)
    business_hours: WebsiteBusinessHours | None = None
    public_address: str | None = Field(default=None, max_length=255)


class WebsiteLogoAIGenerateRequest(BaseModel):
    prompt_description: str = Field(..., min_length=3, max_length=500)
    style_hint: str = Field(default="minimal_modern", max_length=48)


class WebsiteLogoDecideRequest(BaseModel):
    proposal_id: str = Field(..., min_length=4, max_length=64)
    approve: bool = True


def _get_storage(request: Request) -> ObjectStorage:
    return request.app.state.object_storage


@router.get("/status")
def get_website_lock_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_permission("store.manage")),
) -> dict[str, Any]:
    unlocked, exp = is_website_stepup_unlocked(
        request, current_user=actor, settings=settings, db=db
    )
    return {
        "unlocked": unlocked,
        "expires_at": exp,
        "ttl_remaining_seconds": max(0, int(exp - time.time())) if (unlocked and exp) else 0,
    }


@router.post("/unlock-2fa")
def unlock_website_module_with_2fa(
    payload: WebsiteUnlock2FARequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_permission("store.manage")),
) -> dict[str, Any]:
    require_fresh_second_factor(request, db, settings, actor, payload.code, allow_same_step=True)
    ttl_seconds = 1800
    token = create_stepup_token(
        user_id=actor.id,
        purpose="website_manage",
        auth_version=compute_auth_version(actor),
        settings=settings,
        ttl_seconds=ttl_seconds,
        session_jti=current_session_jti(request),
    )
    response.set_cookie(
        key=WEBSITE_2FA_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )
    record_audit_log(
        db,
        action="website.2fa_unlocked",
        entity_type="user",
        entity_id=actor.id,
        actor_user=actor,
        request_id=getattr(request.state, "request_id", None),
        commit=True,
    )
    return {
        "unlocked": True,
        "stepup_token": token,
        "expires_in_seconds": ttl_seconds,
    }


@router.post("/lock-2fa")
def lock_website_module(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _actor: User = Depends(require_permission("store.manage")),
) -> dict[str, bool]:
    # Revoga o jti do step-up token no servidor para impedir reutilizacao via header X-Website-2FA-Token
    stepup_tok = extract_website_stepup_token(request)
    if stepup_tok:
        revoke_session_token(stepup_tok, settings, db=db, allow_challenge=True)
    response.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")
    return {"unlocked": False}


@router.get("")
def get_website_branding(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.get_branding_workspace_state(db, settings=settings)


@router.put("/identity")
def update_website_identity(
    payload: WebsiteIdentityUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.update_institutional_identity(
        db,
        store_name=payload.store_name,
        tagline=payload.tagline,
        legal_name=payload.legal_name,
        address=payload.address,
        support_channels=payload.support_channels,
        hero_title=payload.hero_title,
        postal_code=payload.postal_code,
        business_hours=(
            payload.business_hours.model_dump(mode="json", exclude_none=True) if payload.business_hours else None
        ),
        public_address=payload.public_address,
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/logo/upload")
async def upload_manual_logo_preview(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_storage),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    content = await read_upload_bounded(file, max_bytes=settings.max_upload_size_bytes)
    return await run_in_threadpool(
        website_branding_service.stage_manual_logo_proposal,
        db,
        filename=file.filename or "logo.png",
        content=content,
        storage=storage,
        actor_user=actor,
        settings=settings,
    )


@router.post("/logo/ai-generate")
def generate_ai_logo(
    payload: WebsiteLogoAIGenerateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_storage),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.generate_ai_logo_proposal(
        db,
        prompt_description=payload.prompt_description,
        style_hint=payload.style_hint,
        storage=storage,
        image_provider=getattr(request.app.state, "brand_image_provider", None),
        actor_user=actor,
        settings=settings,
    )


@router.post("/logo/decide")
def decide_logo(
    payload: WebsiteLogoDecideRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.decide_logo_proposal(
        db,
        proposal_id=payload.proposal_id,
        approve=payload.approve,
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/logo/clear")
def clear_logo(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.clear_active_logo(
        db,
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/favicon/upload")
async def upload_favicon(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_storage),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    content = await read_upload_bounded(file, max_bytes=min(settings.max_upload_size_bytes, 2 * 1024 * 1024))
    return await run_in_threadpool(
        website_branding_service.upload_active_favicon,
        db,
        filename=file.filename or "favicon.png",
        content=content,
        storage=storage,
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.post("/favicon/clear")
def clear_favicon(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return website_branding_service.clear_active_favicon(
        db,
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )
