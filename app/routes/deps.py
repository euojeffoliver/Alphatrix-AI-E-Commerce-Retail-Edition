"""Dependencias FastAPI reutilizaveis para sessao, autenticacao, RBAC e carrinho."""

from __future__ import annotations

import hmac

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError, AuthorizationError
from app.services.auth_service import get_active_user_by_id
from app.services.rbac_service import is_admin_role, is_panel_role, user_has_permission
from app.services.security import (
    compute_auth_version,
    verify_session_token,
    verify_stepup_token,
)

CART_COOKIE_NAME = "alphatrix_cart"
CART_HEADER_NAME = "X-Cart-Token"
WEBSITE_2FA_COOKIE_NAME = "alphatrix_website_2fa"
WEBSITE_2FA_HEADER_NAME = "X-Website-2FA-Token"


def get_app_settings(request: Request) -> Settings:
    """Return Settings bound to the active FastAPI application state."""
    return request.app.state.settings


def extract_session_token(request: Request, settings: Settings) -> str | None:
    """Extract session token from HTTPOnly cookie or Authorization Bearer header."""
    cookie_token = request.cookies.get(settings.session_cookie_name)
    if cookie_token:
        return cookie_token

    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    return None


def get_current_user_optional(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> User | None:
    """Return active User ONLY if session token has verified MFA and matches current 2FA state."""
    token = extract_session_token(request, settings)
    if not token:
        return None

    payload = verify_session_token(token, settings, db=db)
    if payload is None or payload.get("mfa") is not True:
        return None

    user_id = payload.get("sub")
    if not isinstance(user_id, int):
        return None

    user = get_active_user_by_id(db, user_id)
    if user is None or not user.totp_verified or not user.totp_secret_enc:
        return None

    # Exige auth_ver valido em todo token de sessao para garantir invalidacao apos troca de senha ou 2FA
    token_auth_ver = payload.get("auth_ver")
    if not token_auth_ver or not hmac.compare_digest(
        str(token_auth_ver), compute_auth_version(user)
    ):
        return None

    request.state.session_mfa_verified = True
    return user


def get_current_user(
    user: User | None = Depends(get_current_user_optional),
) -> User:
    """Require an authenticated active User (HTTP 401 otherwise)."""
    if user is None:
        raise AuthenticationError("Authentication required to access this resource")
    return user


def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Enforce backend-level administrator authorization with verified MFA (HTTP 403 otherwise)."""
    if not current_user.totp_verified:
        raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
    if not is_admin_role(current_user.role):
        raise AuthorizationError("Administrator privileges required")
    return current_user


def require_super_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Restringe recursos de governanca da plataforma ao papel super_admin."""
    if not current_user.totp_verified:
        raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
    if (current_user.role or "").strip().lower() != "super_admin":
        raise AuthorizationError("Super administrator privileges required")
    return current_user


def require_panel_access(
    current_user: User = Depends(get_current_user),
) -> User:
    """Permite acesso ao painel administrativo para admin, company_admin, super_admin e staff com 2FA."""
    if not current_user.totp_verified:
        raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
    if not is_panel_role(current_user.role):
        raise AuthorizationError("Panel privileges required")
    return current_user


def require_permission(permission: str):
    """Fabrica dependencia FastAPI que valida permissao granular no backend com MFA."""

    def _checker(current_user: User = Depends(get_current_user)) -> User:
        if not current_user.totp_verified:
            raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
        if not user_has_permission(current_user, permission):
            raise AuthorizationError(
                f"Permissão insuficiente no backend ({permission}).",
                details={"required_permission": permission, "role": current_user.role},
            )
        return current_user

    return _checker


def extract_website_stepup_token(request: Request) -> str | None:
    """Extrai token step-up 2FA para edicao do modulo Website."""
    header_tok = (request.headers.get(WEBSITE_2FA_HEADER_NAME) or "").strip()
    if header_tok:
        return header_tok
    cookie_tok = (request.cookies.get(WEBSITE_2FA_COOKIE_NAME) or "").strip()
    return cookie_tok or None


def is_website_stepup_unlocked(
    request: Request,
    *,
    current_user: User,
    settings: Settings,
    db: Session,
) -> tuple[bool, int | None]:
    """Retorna True e timestamp exp se o usuario desbloqueou o modulo Website com 2FA."""
    if not current_user.totp_verified or not current_user.totp_secret_enc:
        return False, None
    token = extract_website_stepup_token(request)
    if not token:
        return False, None
    payload = verify_stepup_token(
        token,
        expected_purpose="website_manage",
        settings=settings,
        db=db,
    )
    if payload is None or payload.get("sub") != current_user.id:
        return False, None
    if not hmac.compare_digest(
        str(payload.get("auth_ver") or ""), compute_auth_version(current_user)
    ):
        return False, None
    exp = payload.get("exp")
    return True, (int(exp) if isinstance(exp, int) else None)


def require_website_stepup_2fa(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(require_permission("store.manage")),
) -> User:
    """Bloqueia leitura/alteracao do modulo Website sem desbloqueio 2FA ativo."""
    unlocked, _exp = is_website_stepup_unlocked(
        request, current_user=current_user, settings=settings, db=db
    )
    if not unlocked:
        raise AuthorizationError(
            "Autenticação de dois fatores (2FA) exigida antes de acessar ou editar o módulo Website.",
            details={"code": "WEBSITE_2FA_REQUIRED", "module": "website"},
        )
    return current_user


def get_optional_cart_token(request: Request) -> str | None:
    """Extract anonymous shopping cart session token from cookie or custom header."""
    return request.cookies.get(CART_COOKIE_NAME) or request.headers.get(CART_HEADER_NAME)
