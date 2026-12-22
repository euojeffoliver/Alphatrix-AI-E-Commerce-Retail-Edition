"""Rotas de autenticacao, cadastro e gerenciamento de sessao."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError
from app.routes.deps import (
    CART_COOKIE_NAME,
    WEBSITE_2FA_COOKIE_NAME,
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
    TwoFactorRotateRequest,
    TwoFactorVerifyRequest,
    UserLoginRequest,
    UserPublicResponse,
    UserRegisterRequest,
)
from app.services import auth_service, cart_service
from app.services.security import (
    compute_auth_version,
    create_challenge_token,
    create_session_token,
    revoke_session_token,
    verify_challenge_token,
)
from app.services.totp_service import (
    TWO_FACTOR_HYPHEN_ERROR_MSG,
    check_attempt_cooldown,
    clear_challenge_failures,
    clear_failed_attempts,
    format_cooldown_pt,
    record_failed_attempt,
)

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


def _clear_pending_session(
    request: Request,
    response: Response,
    settings: Settings,
    db: Session,
) -> None:
    """Revoga tokens de sessao e step-up preexistentes e limpa cookies no servidor."""
    for candidate in (
        extract_session_token(request, settings),
        request.cookies.get("akitem_session"),
    ):
        if candidate:
            revoke_session_token(candidate, settings, db=db)
    stepup_candidate = (
        request.cookies.get(WEBSITE_2FA_COOKIE_NAME)
        or request.headers.get("X-Website-2FA-Token")
    )
    if stepup_candidate:
        revoke_session_token(stepup_candidate, settings, db=db, allow_challenge=True)
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    response.delete_cookie(key="akitem_session", path="/")
    response.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")


def _complete_authenticated_session(
    *,
    response: Response,
    db: Session,
    settings: Settings,
    user: User,
    cart_token: str | None,
    message: str,
) -> AuthSessionResponse:
    if not user.totp_verified or not user.totp_secret_enc:
        raise AuthenticationError("Autenticação em 2 fatores (MFA) ainda não foi verificada.")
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
    token = create_session_token(
        user_id=user.id,
        role=user.role,
        settings=settings,
        mfa_verified=True,
        auth_version=compute_auth_version(user),
    )
    _set_session_cookie(response, token, settings)
    if settings.session_cookie_name != "akitem_session":
        response.delete_cookie(key="akitem_session", path="/")
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=token,
        requires_2fa=False,
        enrollment_required=False,
        message=message,
    )


def _issue_enrollment_challenge(
    *,
    db: Session,
    settings: Settings,
    user: User,
    message: str,
) -> AuthSessionResponse:
    bundle = auth_service.prepare_totp_enrollment(
        db, user=user, settings=settings, force_new_secret=True
    )
    challenge = create_challenge_token(
        user_id=user.id, purpose="2fa_enroll", settings=settings, ttl_seconds=900
    )
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=None,
        requires_2fa=True,
        enrollment_required=True,
        challenge_token=challenge,
        totp_qr_data_uri=bundle["qr_data_uri"],
        totp_manual_secret=bundle["manual_secret"],
        otpauth_uri=bundle["otpauth_uri"],
        recovery_codes=bundle["recovery_codes"],
        message=message,
    )


@router.post(
    "/register",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new customer account (returns 2FA QR enrollment challenge)",
)
def register(
    payload: UserRegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthSessionResponse:
    user = auth_service.register_customer(db, payload, settings=settings)
    _clear_pending_session(request, response, settings, db)
    return _issue_enrollment_challenge(
        db=db,
        settings=settings,
        user=user,
        message="Conta criada! Escaneie o QR Code no aplicativo autenticador e confirme o código de 6 dígitos.",
    )


@router.post(
    "/setup-admin",
    response_model=AuthSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create first administrator account on clean installation (returns 2FA enrollment)",
)
def setup_admin(
    payload: AdminSetupRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthSessionResponse:
    admin_user = auth_service.setup_initial_admin(db, payload, settings=settings)
    _clear_pending_session(request, response, settings, db)
    return _issue_enrollment_challenge(
        db=db,
        settings=settings,
        user=admin_user,
        message="Administrador criado! Escaneie o QR Code 2FA e confirme o código para acessar o painel.",
    )


@router.post(
    "/login",
    response_model=AuthSessionResponse,
    summary="Authenticate customer or administrator (enforces mandatory 2FA)",
)
def login(
    payload: UserLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    redis_client = getattr(request.app.state, "redis_client", None)
    login_scope = f"login:{payload.email.strip().lower()}"
    wait_login = check_attempt_cooldown(login_scope, redis_client=redis_client)
    if wait_login > 0:
        raise AuthenticationError(
            f"Limite de tentativas temporariamente bloqueado. Aguarde {format_cooldown_pt(wait_login)} antes de tentar novamente."
        )

    try:
        user = auth_service.authenticate_user(db, email=payload.email, password=payload.password)
    except AuthenticationError:
        fail_count, lock_sec = record_failed_attempt(login_scope, redis_client=redis_client)
        if lock_sec > 0:
            raise AuthenticationError(
                f"E-mail ou senha inválidos. Você errou {fail_count} vezes: aguarde {format_cooldown_pt(lock_sec)} para tentar novamente."
            )
        raise

    clear_failed_attempts(login_scope, redis_client=redis_client)
    # Limpa/revoga eventual sessao preexistente ao iniciar desafio de segundo fator
    _clear_pending_session(request, response, settings, db)

    if not user.totp_verified or not user.totp_secret_enc:
        return _issue_enrollment_challenge(
            db=db,
            settings=settings,
            user=user,
            message="Ative a autenticação de 2 fatores escaneando o QR Code antes de entrar.",
        )

    if payload.totp_code is not None:
        mfa_scope = f"2fa:{user.id}"
        wait_mfa = check_attempt_cooldown(mfa_scope, redis_client=redis_client)
        if wait_mfa > 0:
            raise AuthenticationError(
                f"Limite de tentativas temporariamente bloqueado. Aguarde {format_cooldown_pt(wait_mfa)} antes de tentar novamente (adicione o - no código, ex.: 123-123)."
            )
        if not auth_service.verify_user_second_factor(
            db, user=user, code=payload.totp_code, settings=settings
        ):
            fail_count, lock_sec = record_failed_attempt(mfa_scope, redis_client=redis_client)
            if lock_sec > 0:
                raise AuthenticationError(
                    f"Código 2FA inválido (adicione o - no código, ex.: 123-123). Você errou {fail_count} vezes: aguarde {format_cooldown_pt(lock_sec)} para tentar novamente."
                )
            raise AuthenticationError(TWO_FACTOR_HYPHEN_ERROR_MSG)
        clear_failed_attempts(mfa_scope, redis_client=redis_client)
        return _complete_authenticated_session(
            response=response,
            db=db,
            settings=settings,
            user=user,
            cart_token=cart_token,
            message="Authenticated successfully",
        )

    challenge = create_challenge_token(
        user_id=user.id, purpose="2fa_verify", settings=settings, ttl_seconds=900
    )
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=None,
        requires_2fa=True,
        enrollment_required=False,
        challenge_token=challenge,
        message="Informe o código de 6 dígitos do aplicativo autenticador ou um código de recuperação.",
    )


@router.post(
    "/2fa/verify",
    response_model=AuthSessionResponse,
    summary="Complete login or initial 2FA enrollment with TOTP or recovery code",
)
def verify_two_factor(
    payload: TwoFactorVerifyRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    challenge = verify_challenge_token(
        payload.challenge_token, expected_purpose="2fa_verify", settings=settings, db=db
    ) or verify_challenge_token(
        payload.challenge_token, expected_purpose="2fa_enroll", settings=settings, db=db
    )
    if challenge is None:
        raise AuthenticationError("Desafio 2FA inválido ou expirado. Faça login novamente.")

    user = auth_service.get_active_user_by_id(db, int(challenge["sub"]))
    if user is None:
        raise AuthenticationError("Usuário não encontrado ou inativo.")

    jti = str(challenge.get("jti") or "")
    redis_client = getattr(request.app.state, "redis_client", None)
    mfa_scope = f"2fa:{user.id}"
    wait_sec = check_attempt_cooldown(mfa_scope, redis_client=redis_client)
    if wait_sec > 0:
        raise AuthenticationError(
            f"Limite de tentativas temporariamente bloqueado. Aguarde {format_cooldown_pt(wait_sec)} antes de tentar novamente (adicione o - no código, ex.: 123-123)."
        )

    if not auth_service.verify_user_second_factor(
        db, user=user, code=payload.code, settings=settings
    ):
        fail_count, lock_sec = record_failed_attempt(mfa_scope, redis_client=redis_client)
        if lock_sec > 0:
            raise AuthenticationError(
                f"Código 2FA inválido (adicione o - no código, ex.: 123-123). Você errou {fail_count} vezes: aguarde {format_cooldown_pt(lock_sec)} para tentar novamente."
            )
        raise AuthenticationError(TWO_FACTOR_HYPHEN_ERROR_MSG)

    clear_failed_attempts(mfa_scope, redis_client=redis_client)
    clear_challenge_failures(jti, redis_client=redis_client)
    revoke_session_token(payload.challenge_token, settings, db=db, allow_challenge=True)
    return _complete_authenticated_session(
        response=response,
        db=db,
        settings=settings,
        user=user,
        cart_token=cart_token,
        message="Autenticação em 2 fatores concluída com sucesso.",
    )


@router.get(
    "/2fa/status",
    summary="Inspect 2FA protection status for current authenticated user",
)
def get_two_factor_status(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {
        "totp_verified": bool(current_user.totp_verified),
        "remaining_recovery_codes": len(current_user.totp_recovery_hashes_json or []),
    }


@router.post(
    "/2fa/rotate",
    response_model=AuthSessionResponse,
    summary="Rotate TOTP secret using current verified second-factor code",
)
def rotate_two_factor(
    payload: TwoFactorRotateRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(get_current_user),
) -> AuthSessionResponse:
    redis_client = getattr(request.app.state, "redis_client", None)
    mfa_scope = f"2fa:{current_user.id}"
    wait_sec = check_attempt_cooldown(mfa_scope, redis_client=redis_client)
    if wait_sec > 0:
        raise AuthenticationError(
            f"Limite de tentativas temporariamente bloqueado. Aguarde {format_cooldown_pt(wait_sec)} antes de tentar novamente (adicione o - no código, ex.: 123-123)."
        )
    if not auth_service.verify_user_second_factor(
        db, user=current_user, code=payload.current_code, settings=settings
    ):
        fail_count, lock_sec = record_failed_attempt(mfa_scope, redis_client=redis_client)
        if lock_sec > 0:
            raise AuthenticationError(
                f"Código 2FA atual inválido (adicione o - no código, ex.: 123-123). Você errou {fail_count} vezes: aguarde {format_cooldown_pt(lock_sec)} para tentar novamente."
            )
        raise AuthenticationError(
            "Código 2FA atual inválido. Adicione o hífen (-) no código (ex.: 123-123)."
        )
    clear_failed_attempts(mfa_scope, redis_client=redis_client)
    # Revoga imediatamente o token da sessao antiga e cookies antes de emitir novo desafio 2FA
    _clear_pending_session(request, response, settings, db)
    record_audit_log(
        db,
        action="auth.2fa_rotated",
        entity_type="user",
        entity_id=current_user.id,
        actor_user=current_user,
        commit=True,
    )
    return _issue_enrollment_challenge(
        db=db,
        settings=settings,
        user=current_user,
        message="Novo segredo 2FA gerado. Escaneie o QR Code e confirme o novo código.",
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
    _clear_pending_session(request, response, settings, db)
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
