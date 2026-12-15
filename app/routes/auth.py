"""Rotas de autenticacao, cadastro e gerenciamento de sessao."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.routes.deps import (
    CART_COOKIE_NAME,
    extract_session_token,
    get_app_settings,
    get_current_user,
    get_optional_cart_token,
    require_admin,
)
from app.schemas.auth import (
    AdminSetupRequest,
    AuthSessionResponse,
    LogoutResponse,
    UserLoginRequest,
    UserPublicResponse,
    UserRegisterRequest,
)
from app.services import auth_service, cart_service
from app.services.security import create_session_token, revoke_session_token

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )


@router.post(
    "/register",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new customer account",
)
def register(
    payload: UserRegisterRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    user = auth_service.register_customer(db, payload)
    if cart_token:
        merged_cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=user)
        response.set_cookie(
            key=CART_COOKIE_NAME,
            value=merged_cart.session_token,
            httponly=True,
            samesite="lax",
            secure=settings.app_env == "production",
            path="/",
        )

    token = create_session_token(user_id=user.id, role=user.role, settings=settings)
    _set_session_cookie(response, token, settings)
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=token,
        message="Account created and authenticated successfully",
    )


@router.post(
    "/setup-admin",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create first administrator account on clean installation",
)
def setup_admin(
    payload: AdminSetupRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthSessionResponse:
    admin_user = auth_service.setup_initial_admin(db, payload)
    token = create_session_token(user_id=admin_user.id, role=admin_user.role, settings=settings)
    _set_session_cookie(response, token, settings)
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(admin_user),
        access_token=token,
        message="Initial administrator account created successfully",
    )


@router.post(
    "/login",
    response_model=AuthSessionResponse,
    summary="Authenticate customer or administrator",
)
def login(
    payload: UserLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    user = auth_service.authenticate_user(db, email=payload.email, password=payload.password)
    if cart_token:
        merged_cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=user)
        response.set_cookie(
            key=CART_COOKIE_NAME,
            value=merged_cart.session_token,
            httponly=True,
            samesite="lax",
            secure=settings.app_env == "production",
            path="/",
        )

    token = create_session_token(user_id=user.id, role=user.role, settings=settings)
    _set_session_cookie(response, token, settings)
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=token,
        message="Authenticated successfully",
    )


@router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="End current authenticated session and revoke token server-side",
)
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LogoutResponse:
    token = extract_session_token(request, settings)
    if token:
        revoke_session_token(token, settings, db=db)
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    return LogoutResponse(message="Logged out successfully")


@router.get(
    "/me",
    response_model=UserPublicResponse,
    summary="Get currently authenticated user profile",
)
def get_me(current_user: User = Depends(get_current_user)) -> UserPublicResponse:
    return UserPublicResponse.model_validate(current_user)


@router.get(
    "/admin-check",
    response_model=UserPublicResponse,
    summary="Verify administrator RBAC authorization",
)
def admin_check(admin_user: User = Depends(require_admin)) -> UserPublicResponse:
    return UserPublicResponse.model_validate(admin_user)
