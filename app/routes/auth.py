"""Rotas de autenticacao, cadastro e gerenciamento de sessao."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response, status
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError, ExternalServiceError
from app.routes.deps import (
    CART_COOKIE_NAME,
    WEBSITE_2FA_COOKIE_NAME,
    attempt_store,
    audit_context,
    extract_session_token,
    get_app_settings,
    get_current_user,
    get_optional_cart_token,
    refuse_while_waiting,
    require_admin,
    require_fresh_second_factor,
)
from app.schemas.auth import (
    AdminSetupRequest,
    AuthSessionResponse,
    ForgotCodeRequest,
    ForgotStartRequest,
    ForgotStepResponse,
    LogoutResponse,
    NewPasswordRequest,
    SignInCodeResendRequest,
    TwoFactorRotateRequest,
    TwoFactorVerifyRequest,
    UserLoginRequest,
    UserPublicResponse,
    UserRegisterRequest,
)
from app.services import account_access, auth_service, cart_service
from app.services.rbac_service import is_admin_role, is_panel_role
from app.services.security import (
    compute_auth_version,
    create_challenge_token,
    create_session_token,
    revoke_session_token,
    verify_challenge_token,
)
from app.services.totp_service import clear_failed_attempts, format_cooldown_pt, record_failed_attempt

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["Authentication"])

_SIGN_IN_EXPIRED = "O prazo acabou. Entre de novo."


def notify_account_change_later(
    request: Request, email: str, phone: str | None, what: str
) -> None:
    """Avisa o dono da conta depois da resposta, em uma sessao propria do banco."""
    with request.app.state.db_manager.session_factory() as db:
        account_access.notify_account_change(
            db,
            request.app.state.settings,
            email=email,
            phone=phone,
            what=what,
            transport=getattr(request.app.state, "wuzapi_http_transport", None),
        )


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
    session_candidate = extract_session_token(request, settings)
    if session_candidate:
        revoke_session_token(session_candidate, settings, db=db)
    stepup_candidate = (
        request.cookies.get(WEBSITE_2FA_COOKIE_NAME)
        or request.headers.get("X-Website-2FA-Token")
    )
    if stepup_candidate:
        revoke_session_token(stepup_candidate, settings, db=db, allow_challenge=True)
    response.delete_cookie(key=settings.session_cookie_name, path="/")
    response.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")


def _complete_authenticated_session(
    *,
    request: Request,
    response: Response,
    db: Session,
    settings: Settings,
    user: User,
    cart_token: str | None,
    message: str,
    confirmed: bool = True,
) -> AuthSessionResponse:
    if account_access.uses_authenticator(user) and not (confirmed and user.totp_verified and user.totp_secret_enc):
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
        mfa_verified=confirmed,
        auth_version=compute_auth_version(user),
    )
    _set_session_cookie(response, token, settings)
    if is_panel_role(user.role):
        record_audit_log(
            db,
            action="auth.panel_signed_in",
            entity_type="user",
            entity_id=user.id,
            actor_user=user,
            **audit_context(request),
            commit=True,
        )
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        access_token=token,
        requires_2fa=False,
        enrollment_required=False,
        phone_required=not is_admin_role(user.role) and user.phone_verified_at is None,
        phone_hint=account_access.mask_phone(user.phone),
        message=message,
    )


def confirm_open_session(request: Request, response: Response, db: Session, settings: Settings, user: User) -> None:
    """O WhatsApp foi confirmado com a conta aberta: troca a sessao provisoria por uma completa."""
    if getattr(request.state, "session_mfa_verified", False):
        return
    if old := extract_session_token(request, settings):
        revoke_session_token(old, settings, db=db)
    token = create_session_token(
        user_id=user.id, role=user.role, settings=settings, auth_version=compute_auth_version(user)
    )
    _set_session_cookie(response, token, settings)


def _start_customer_sign_in(
    *,
    request: Request,
    response: Response,
    db: Session,
    settings: Settings,
    user: User,
    cart_token: str | None,
) -> AuthSessionResponse:
    """Segundo passo do cliente: o codigo que chega no WhatsApp dele."""
    sent = account_access.send_sign_in_code(
        db, settings, user=user, transport=getattr(request.app.state, "wuzapi_http_transport", None)
    )
    if sent.channel is None:
        if user.phone_verified_at is not None:
            raise ExternalServiceError(
                "Não conseguimos enviar o código agora. Tente de novo em alguns minutos ou fale com a loja."
            )
        # Quem nunca confirmou um numero nao tem o que proteger ainda, e a compra nao pode ficar presa
        return _complete_authenticated_session(
            request=request,
            response=response,
            db=db,
            settings=settings,
            user=user,
            cart_token=cart_token,
            message="Você entrou. Não conseguimos enviar o código agora: confirme seu WhatsApp em Meus Pedidos.",
            confirmed=False,
        )
    place = "no seu WhatsApp, número de" if sent.channel == "whatsapp" else "no seu e-mail,"
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        requires_2fa=True,
        challenge_token=create_challenge_token(
            user_id=user.id,
            purpose="customer_code",
            settings=settings,
            ttl_seconds=900,
            extra={"auth_ver": compute_auth_version(user)},
        ),
        second_factor=sent.channel,
        code_sent_to=sent.hint,
        resend_after=sent.resend_after,
        can_correct_phone=user.phone_verified_at is None,
        message=f"Enviamos um código {place} {sent.hint}. Ele vale por 10 minutos.",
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


@router.post("/register", response_model=AuthSessionResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: UserRegisterRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    user = auth_service.register_customer(db, payload, settings=settings)
    _clear_pending_session(request, response, settings, db)
    return _start_customer_sign_in(
        request=request, response=response, db=db, settings=settings, user=user, cart_token=cart_token
    )


@router.post("/setup-admin", response_model=AuthSessionResponse, status_code=status.HTTP_201_CREATED)
def setup_admin(
    payload: AdminSetupRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> AuthSessionResponse:
    # Com um ADM ja criado, a resposta e a mesma com ou sem codigo certo
    if not auth_service.has_admin_user(db):
        auth_service.check_setup_code(settings, payload.setup_code)
    admin_user = auth_service.setup_initial_admin(db, payload, settings=settings)
    _clear_pending_session(request, response, settings, db)
    return _issue_enrollment_challenge(
        db=db,
        settings=settings,
        user=admin_user,
        message="Administrador criado! Escaneie o QR Code 2FA e confirme o código para acessar o painel.",
    )


def _open_access_reset(
    db: Session, settings: Settings, payload: UserLoginRequest
) -> AuthSessionResponse | None:
    """Conta redefinida pelo ADM: o codigo recebido entra no lugar da senha."""
    user = auth_service.find_user_by_email(db, payload.email)
    if user is None or not user.is_active or user.access_reset_at is None:
        return None
    # Nao gasta o codigo: se a pessoa fechar a pagina, ele ainda vale ate vencer
    row = account_access.check_code(
        db, settings, owner=user, purpose="access_reset", code=payload.password, consume=False
    )
    if row is None:
        return None
    by_whatsapp = bool(row.destination) and row.destination == user.phone
    if by_whatsapp and user.phone_verified_at is None:
        user.phone_verified_at = utc_now()
        db.commit()
    return AuthSessionResponse(
        user=UserPublicResponse.model_validate(user),
        new_password_token=create_challenge_token(
            user_id=user.id,
            purpose="access_reset",
            settings=settings,
            ttl_seconds=600,
            extra={"stamp": account_access.reset_stamp(user), "by_whatsapp": by_whatsapp},
        ),
        message="Código confirmado. Crie a sua senha nova.",
    )


def _record_blocked_login(db: Session, request: Request, email: str, failures: int) -> None:
    """Varias senhas erradas em uma conta do painel: pode ser alguem tentando entrar."""
    user = auth_service.find_user_by_email(db, email)
    if user is None or not is_panel_role(user.role):
        return
    logger.warning("Senha errada %d vezes seguidas em uma conta do painel", failures)
    record_audit_log(
        db,
        action="auth.panel_login_blocked",
        entity_type="user",
        entity_id=user.id,
        actor_identifier="sem login",
        after_data={"failures": failures},
        **audit_context(request),
        commit=True,
    )


@router.post("/login", response_model=AuthSessionResponse)
def login(
    payload: UserLoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    """Entrada na loja e no painel: e-mail, senha e segundo passo.

    Senha certa ainda nao abre a sessao. O cliente digita o codigo que chega no WhatsApp. O painel usa o
    aplicativo autenticador, e quem ainda nao ativou precisa ativar primeiro. Errar demais faz esperar.
    """
    store, scope = attempt_store(request, settings), f"login:{payload.email.strip().lower()}"
    refuse_while_waiting(scope, store)
    try:
        user = auth_service.authenticate_user(db, email=payload.email, password=payload.password)
    except AuthenticationError:
        reset_response = _open_access_reset(db, settings, payload)
        if reset_response is not None:
            clear_failed_attempts(scope, **store)
            _clear_pending_session(request, response, settings, db)
            return reset_response
        failures, wait = record_failed_attempt(scope, **store)
        if wait > 0:
            _record_blocked_login(db, request, payload.email, failures)
            raise AuthenticationError(
                f"{auth_service.LOGIN_ERROR} Você errou {failures} vezes: "
                f"aguarde {format_cooldown_pt(wait)} para tentar novamente."
            )
        raise

    clear_failed_attempts(scope, **store)
    # Quem entra de novo larga a sessao que estava aberta neste navegador
    _clear_pending_session(request, response, settings, db)

    if not account_access.uses_authenticator(user):
        return _start_customer_sign_in(
            request=request, response=response, db=db, settings=settings, user=user, cart_token=cart_token
        )

    if not user.totp_verified or not user.totp_secret_enc:
        return _issue_enrollment_challenge(
            db=db,
            settings=settings,
            user=user,
            message="Ative a autenticação de 2 fatores escaneando o QR Code antes de entrar.",
        )

    if payload.totp_code is not None:
        require_fresh_second_factor(request, db, settings, user, payload.totp_code)
        return _complete_authenticated_session(
            request=request,
            response=response,
            db=db,
            settings=settings,
            user=user,
            cart_token=cart_token,
            message="Entrada confirmada.",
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
        message="Informe o código de 6 dígitos do aplicativo autenticador.",
    )


@router.post("/2fa/verify", response_model=AuthSessionResponse)
def verify_two_factor(
    payload: TwoFactorVerifyRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    by_code = verify_challenge_token(
        payload.challenge_token, expected_purpose="customer_code", settings=settings, db=db
    )
    challenge = (
        by_code
        or verify_challenge_token(payload.challenge_token, expected_purpose="2fa_verify", settings=settings, db=db)
        or verify_challenge_token(payload.challenge_token, expected_purpose="2fa_enroll", settings=settings, db=db)
    )
    if challenge is None:
        raise AuthenticationError("Desafio 2FA inválido ou expirado. Faça login novamente.")

    user = auth_service.get_active_user_by_id(db, int(challenge["sub"]))
    if user is None:
        raise AuthenticationError("Usuário não encontrado ou inativo.")

    if by_code is not None:
        _check_customer_code(request, db, settings, user, by_code, payload.code)
    else:
        require_fresh_second_factor(request, db, settings, user, payload.code)
    revoke_session_token(payload.challenge_token, settings, db=db, allow_challenge=True)
    return _complete_authenticated_session(
        request=request,
        response=response,
        db=db,
        settings=settings,
        user=user,
        cart_token=cart_token,
        message="Autenticação em 2 fatores concluída com sucesso.",
    )


def _still_waits_for_code(user: User, challenge: dict[str, Any]) -> bool:
    """A senha trocada ou o acesso redefinido no meio do caminho derruba o passe."""
    same = challenge["extra"]["auth_ver"] == compute_auth_version(user)
    return same and not account_access.uses_authenticator(user)


def _check_customer_code(
    request: Request, db: Session, settings: Settings, user: User, challenge: dict[str, Any], code: str
) -> None:
    """Codigo do WhatsApp. Os erros somam na mesma conta do 2FA, com a mesma espera crescente."""
    if not _still_waits_for_code(user, challenge):
        raise AuthenticationError(_SIGN_IN_EXPIRED)
    store, scope = attempt_store(request, settings), f"2fa:{user.id}"
    refuse_while_waiting(scope, store)
    if not account_access.confirm_sign_in_code(db, settings, user=user, code=code):
        record_failed_attempt(scope, **store)
        raise AuthenticationError("Código errado ou vencido. Confira ou peça outro.")
    clear_failed_attempts(scope, **store)


@router.post("/2fa/resend", response_model=AuthSessionResponse)
def resend_customer_code(
    payload: SignInCodeResendRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    """Outro codigo para quem ja acertou a senha. Tambem corrige o numero digitado errado no cadastro."""
    challenge = verify_challenge_token(
        payload.challenge_token, expected_purpose="customer_code", settings=settings, db=db
    )
    user = auth_service.get_active_user_by_id(db, int(challenge["sub"])) if challenge else None
    if challenge is None or user is None or not _still_waits_for_code(user, challenge):
        raise AuthenticationError(_SIGN_IN_EXPIRED)
    if payload.phone:
        account_access.correct_new_phone(db, user=user, phone=payload.phone)
    return _start_customer_sign_in(
        request=request, response=response, db=db, settings=settings, user=user, cart_token=cart_token
    )


@router.post("/access-reset", response_model=AuthSessionResponse)
def finish_access_reset(
    payload: NewPasswordRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> AuthSessionResponse:
    challenge = verify_challenge_token(
        payload.token, expected_purpose="access_reset", settings=settings, db=db
    )
    user = auth_service.get_active_user_by_id(db, int(challenge["sub"])) if challenge else None
    if (
        challenge is None
        or user is None
        or user.access_reset_at is None
        or challenge["extra"]["stamp"] != account_access.reset_stamp(user)
    ):
        raise AuthenticationError("O prazo acabou. Peça um código novo para a loja.")
    account_access.set_new_password(
        db,
        user=user,
        password=payload.new_password,
        action="account.access_recreated",
        audit=audit_context(request),
    )
    revoke_session_token(payload.token, settings, db=db, allow_challenge=True)
    _clear_pending_session(request, response, settings, db)
    if not account_access.uses_authenticator(user):
        # O codigo da redefinicao ja chegou no WhatsApp da pessoa: nao pede outro
        if challenge["extra"].get("by_whatsapp"):
            return _complete_authenticated_session(
                request=request,
                response=response,
                db=db,
                settings=settings,
                user=user,
                cart_token=cart_token,
                message="Senha criada. Você já entrou.",
            )
        return _start_customer_sign_in(
            request=request, response=response, db=db, settings=settings, user=user, cart_token=cart_token
        )
    return _issue_enrollment_challenge(
        db=db,
        settings=settings,
        user=user,
        message="Senha criada. Agora leia o QR Code no aplicativo autenticador.",
    )


_FORGOT_SENT = (
    "Se a conta existir e tiver um WhatsApp confirmado, enviamos um código. Ele vale por 10 minutos."
)
_FORGOT_EXPIRED = "O prazo acabou. Comece de novo em Esqueci a senha."


def _send_forgot_code_later(request: Request, email: str) -> None:
    with request.app.state.db_manager.session_factory() as db:
        account_access.send_forgot_code(
            db,
            request.app.state.settings,
            email=email,
            transport=getattr(request.app.state, "wuzapi_http_transport", None),
        )


@router.post("/forgot", response_model=ForgotStepResponse)
def forgot_start(
    payload: ForgotStartRequest,
    request: Request,
    background: BackgroundTasks,
    settings: Settings = Depends(get_app_settings),
) -> ForgotStepResponse:
    email = payload.email.strip().lower()
    background.add_task(_send_forgot_code_later, request, email)
    # O passe leva so o e-mail digitado: nada nele diz se a conta existe
    token = create_challenge_token(
        user_id=0, purpose="forgot_code", settings=settings, ttl_seconds=900, extra={"email": email}
    )
    return ForgotStepResponse(token=token, message=_FORGOT_SENT)


@router.post("/forgot/code", response_model=ForgotStepResponse)
def forgot_check_code(
    payload: ForgotCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ForgotStepResponse:
    challenge = verify_challenge_token(
        payload.token, expected_purpose="forgot_code", settings=settings, db=db
    )
    if challenge is None:
        raise AuthenticationError(_FORGOT_EXPIRED)
    email = challenge["extra"]["email"]
    scope = f"forgot:{email}"
    store = attempt_store(request, settings)
    refuse_while_waiting(scope, store)
    user = account_access.find_forgot_account(db, email)
    if user is None or not account_access.check_code(
        db, settings, owner=user, purpose="forgot_password", code=payload.code
    ):
        record_failed_attempt(scope, **store)
        raise AuthenticationError("Código errado ou vencido. Confira ou peça outro.")
    clear_failed_attempts(scope, **store)
    revoke_session_token(payload.token, settings, db=db, allow_challenge=True)
    if not account_access.uses_authenticator(user):
        return ForgotStepResponse(
            token=_forgot_step_token(user, "forgot_password", settings),
            message="Código confirmado. Crie a sua senha nova.",
            needs_2fa=False,
        )
    return ForgotStepResponse(
        token=_forgot_step_token(user, "forgot_2fa", settings),
        message="Código confirmado. Agora digite o código do seu aplicativo autenticador.",
    )


def _forgot_step_token(user: User, purpose: str, settings: Settings) -> str:
    return create_challenge_token(
        user_id=user.id,
        purpose=purpose,
        settings=settings,
        ttl_seconds=600,
        extra={"auth_ver": compute_auth_version(user)},
    )


def _forgot_step_user(db: Session, settings: Settings, token: str, purpose: str) -> User:
    challenge = verify_challenge_token(token, expected_purpose=purpose, settings=settings, db=db)
    user = auth_service.get_active_user_by_id(db, int(challenge["sub"])) if challenge else None
    # Se a senha ou o 2FA mudou no meio do caminho, esta recuperacao nao vale mais
    if (
        challenge is None
        or user is None
        or challenge["extra"]["auth_ver"] != compute_auth_version(user)
    ):
        raise AuthenticationError(_FORGOT_EXPIRED)
    return user


@router.post("/forgot/2fa", response_model=ForgotStepResponse)
def forgot_check_second_factor(
    payload: ForgotCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> ForgotStepResponse:
    user = _forgot_step_user(db, settings, payload.token, "forgot_2fa")
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="account.forgot_2fa_failed"
    )
    revoke_session_token(payload.token, settings, db=db, allow_challenge=True)
    return ForgotStepResponse(
        token=_forgot_step_token(user, "forgot_password", settings),
        message="Tudo certo. Crie a sua senha nova.",
    )


@router.post("/forgot/password")
def forgot_save_password(
    payload: NewPasswordRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    user = _forgot_step_user(db, settings, payload.token, "forgot_password")
    account_access.set_new_password(
        db,
        user=user,
        password=payload.new_password,
        action="account.password_recovered",
        audit=audit_context(request),
    )
    revoke_session_token(payload.token, settings, db=db, allow_challenge=True)
    _clear_pending_session(request, response, settings, db)
    background.add_task(
        notify_account_change_later, request, user.email, user.phone, "A senha da sua conta foi trocada."
    )
    return {"message": "Senha trocada. Entre com a senha nova."}


@router.get("/2fa/status")
def get_two_factor_status(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    return {
        "totp_verified": bool(current_user.totp_verified),
        "remaining_recovery_codes": len(current_user.totp_recovery_hashes_json or []),
    }


@router.post("/2fa/rotate", response_model=AuthSessionResponse)
def rotate_two_factor(
    payload: TwoFactorRotateRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(get_current_user),
) -> AuthSessionResponse:
    require_fresh_second_factor(request, db, settings, current_user, payload.current_code)
    # A sessao antiga cai antes de o QR Code novo aparecer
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


@router.post("/logout", response_model=LogoutResponse)
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> LogoutResponse:
    _clear_pending_session(request, response, settings, db)
    return LogoutResponse(message="Você saiu da conta.")


@router.get("/me", response_model=UserPublicResponse)
def get_me(current_user: User = Depends(get_current_user)) -> UserPublicResponse:
    return UserPublicResponse.model_validate(current_user)


@router.get("/admin-check", response_model=UserPublicResponse)
def admin_check(admin_user: User = Depends(require_admin)) -> UserPublicResponse:
    return UserPublicResponse.model_validate(admin_user)
