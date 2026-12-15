"""Dependencias FastAPI reutilizaveis para sessao, autenticacao, RBAC e carrinho."""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError, AuthorizationError
from app.services.auth_service import get_active_user_by_id
from app.services.security import verify_session_token

CART_COOKIE_NAME = "akitem_cart"
CART_HEADER_NAME = "X-Cart-Token"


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
    """Return the authenticated active User if a valid session exists, otherwise None."""
    token = extract_session_token(request, settings)
    if not token:
        return None

    payload = verify_session_token(token, settings, db=db)
    if payload is None:
        return None

    user_id = payload.get("sub")
    if not isinstance(user_id, int):
        return None

    return get_active_user_by_id(db, user_id)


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
    """Enforce backend-level administrator authorization (HTTP 403 otherwise)."""
    if current_user.role != "admin":
        raise AuthorizationError("Administrator privileges required")
    return current_user


def get_optional_cart_token(request: Request) -> str | None:
    """Extract anonymous shopping cart session token from cookie or custom header."""
    return request.cookies.get(CART_COOKIE_NAME) or request.headers.get(CART_HEADER_NAME)
