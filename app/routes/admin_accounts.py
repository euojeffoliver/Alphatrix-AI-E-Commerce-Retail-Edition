"""Contas do sistema em Seguranca e sistema: lista e Redefinir. So ADM, com a aba liberada por 2FA."""

from __future__ import annotations

import hmac
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.routes.deps import (
    audit_context,
    current_session_jti,
    get_app_settings,
    require_admin,
    require_fresh_second_factor,
)
from app.services import account_access
from app.services.rbac_service import PANEL_ROLES, is_admin_role
from app.services.security import (
    compute_auth_version,
    create_stepup_token,
    revoke_session_token,
    verify_stepup_token,
)

router = APIRouter(prefix="/api/v1/admin/accounts", tags=["Admin Accounts"])

SECURITY_2FA_COOKIE_NAME = "alphatrix_security_2fa"
_PURPOSE = "security_manage"
_UNLOCK_SECONDS = 600
_PAGE_SIZE = 20


class SecondFactorRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=24)


class ResetAccessRequest(SecondFactorRequest):
    # So quando a pessoa trocou de numero e a loja conferiu o documento
    new_phone: str | None = Field(default=None, min_length=10, max_length=32)
    identity_checked: bool = False


def _unlocked_until(
    request: Request, db: Session, settings: Settings, admin: User
) -> int | None:
    """Fim do desbloqueio, preso a esta sessao e ao 2FA atual do ADM."""
    token = request.cookies.get(SECURITY_2FA_COOKIE_NAME)
    payload = (
        verify_stepup_token(token, expected_purpose=_PURPOSE, settings=settings, db=db)
        if token
        else None
    )
    if (
        payload is None
        or payload.get("sub") != admin.id
        or not hmac.compare_digest(str(payload.get("sid") or ""), current_session_jti(request))
        or not hmac.compare_digest(
            str(payload.get("auth_ver") or ""), compute_auth_version(admin)
        )
    ):
        return None
    return int(payload["exp"])


def require_security_unlocked(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin: User = Depends(require_admin),
) -> User:
    if _unlocked_until(request, db, settings, admin) is None:
        raise AuthorizationError(
            "Digite o código do 2FA para abrir Segurança e sistema.",
            details={"code": "SECURITY_2FA_REQUIRED"},
        )
    return admin


@router.get("/lock")
def lock_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    until = _unlocked_until(request, db, settings, admin)
    return {
        "unlocked": until is not None,
        "seconds_left": max(0, until - int(time.time())) if until else 0,
    }


@router.post("/unlock")
def unlock(
    payload: SecondFactorRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin: User = Depends(require_admin),
) -> dict[str, Any]:
    require_fresh_second_factor(
        request, db, settings, admin, payload.code, failed_action="security.unlock_failed"
    )
    token = create_stepup_token(
        user_id=admin.id,
        purpose=_PURPOSE,
        auth_version=compute_auth_version(admin),
        settings=settings,
        ttl_seconds=_UNLOCK_SECONDS,
        session_jti=current_session_jti(request),
    )
    response.set_cookie(
        key=SECURITY_2FA_COOKIE_NAME,
        value=token,
        max_age=_UNLOCK_SECONDS,
        httponly=True,
        samesite="strict",
        secure=settings.app_env == "production",
        path="/",
    )
    record_audit_log(
        db,
        action="security.unlocked",
        entity_type="user",
        entity_id=admin.id,
        actor_user=admin,
        **audit_context(request),
        commit=True,
    )
    return {"unlocked": True, "seconds_left": _UNLOCK_SECONDS}


@router.post("/lock")
def lock(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin: User = Depends(require_admin),
) -> dict[str, bool]:
    token = request.cookies.get(SECURITY_2FA_COOKIE_NAME)
    if token:
        revoke_session_token(token, settings, db=db, allow_challenge=True)
    response.delete_cookie(key=SECURITY_2FA_COOKIE_NAME, path="/")
    return {"unlocked": False}


def _serialize(user: User, admin: User) -> dict[str, Any]:
    return {
        "id": user.id,
        "name": user.full_name,
        "email": user.email,
        "role": user.role,
        "active": user.is_active,
        "phone": account_access.mask_phone(user.phone),
        "phone_verified": user.phone_verified_at is not None,
        "two_factor": user.totp_verified,
        "uses_app": account_access.uses_authenticator(user),
        "waiting_reset": user.access_reset_at is not None,
        "is_me": user.id == admin.id,
        # A conta de ADM recebe o codigo em maos, nunca pelo WhatsApp da loja
        "uses_whatsapp": not is_admin_role(user.role) and bool(user.phone),
    }


@router.get("")
def list_accounts(
    group: Literal["team", "customers"] = "team",
    search: str = Query(default="", max_length=80),
    page: int = Query(default=1, ge=1, le=10_000),
    db: Session = Depends(get_db),
    admin: User = Depends(require_security_unlocked),
) -> dict[str, Any]:
    in_team = User.role.in_(tuple(PANEL_ROLES))
    stmt = select(User).where(in_team if group == "team" else ~in_team)
    term = search.strip().replace("%", "").replace("_", "\\_")
    if term:
        like = f"%{term}%"
        stmt = stmt.where(
            or_(User.full_name.ilike(like, escape="\\"), User.email.ilike(like, escape="\\"))
        )
    rows = db.scalars(
        stmt.order_by(User.full_name, User.id)
        .offset((page - 1) * _PAGE_SIZE)
        .limit(_PAGE_SIZE + 1)
    ).all()
    return {
        "items": [_serialize(user, admin) for user in rows[:_PAGE_SIZE]],
        "page": page,
        "has_more": len(rows) > _PAGE_SIZE,
    }


@router.get("/{user_id}/phone")
def show_phone(
    user_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    admin: User = Depends(require_security_unlocked),
) -> dict[str, str | None]:
    target = db.get(User, user_id)
    if target is None:
        raise ResourceNotFoundError("Conta não encontrada.")
    # Ver o numero inteiro fica registrado, com quem viu
    record_audit_log(
        db,
        action="account.phone_viewed",
        entity_type="user",
        entity_id=target.id,
        actor_user=admin,
        **audit_context(request),
        commit=True,
    )
    response.headers["Cache-Control"] = "no-store"
    return {"phone": target.phone}


@router.post("/{user_id}/reset")
def reset_account(
    user_id: int,
    payload: ResetAccessRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin: User = Depends(require_security_unlocked),
) -> dict[str, Any]:
    if not payload.identity_checked:
        raise DomainValidationError("Confirme que você verificou quem é a pessoa antes de redefinir.")
    target = db.get(User, user_id)
    if target is None or not target.is_active:
        raise ResourceNotFoundError("Conta não encontrada ou desativada.")
    require_fresh_second_factor(
        request, db, settings, admin, payload.code, failed_action="account.reset_2fa_failed"
    )
    result = account_access.reset_access(
        db,
        settings,
        actor=admin,
        target=target,
        new_phone=payload.new_phone,
        audit=audit_context(request),
        transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )
    # A resposta pode trazer o codigo na tela: nada de guardar copia no navegador
    response.headers["Cache-Control"] = "no-store"
    return result
