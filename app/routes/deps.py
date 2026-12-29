"""Dependencias FastAPI reutilizaveis para sessao, autenticacao, RBAC e carrinho."""

from __future__ import annotations

from collections.abc import Callable
import hmac
from typing import Any

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import User
from app.database.session import get_db
from app.exceptions import AuthenticationError, AuthorizationError
from app.services.account_access import uses_authenticator
from app.services.auth_service import (
    get_active_user_by_id,
    verify_user_second_factor,
)
from app.services.rbac_service import is_admin_role, user_has_permission
from app.services.security import (
    compute_auth_version,
    verify_session_token,
    verify_stepup_token,
)
from app.services.site_chat import check_site_chat
from app.services.totp_service import (
    TWO_FACTOR_INVALID_ERROR_MSG,
    check_attempt_cooldown,
    clear_failed_attempts,
    format_cooldown_pt,
    record_failed_attempt,
)

CART_COOKIE_NAME = "alphatrix_cart"
CART_HEADER_NAME = "X-Cart-Token"
WEBSITE_2FA_COOKIE_NAME = "alphatrix_website_2fa"
WEBSITE_2FA_HEADER_NAME = "X-Website-2FA-Token"
MERCADOPAGO_2FA_COOKIE_NAME = "alphatrix_mp_2fa"
MERCADOPAGO_2FA_HEADER_NAME = "X-MercadoPago-2FA-Token"


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def extract_session_token(request: Request, settings: Settings) -> str | None:
    """Pega a sessao do cookie ou do cabecalho Bearer."""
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
    """Devolve a conta so se a sessao for valida e o 2FA dela estiver em dia."""
    token = extract_session_token(request, settings)
    if not token:
        return None

    payload = verify_session_token(token, settings, db=db, allow_unconfirmed=True)
    if payload is None:
        return None

    user_id = payload.get("sub")
    if not isinstance(user_id, int):
        return None

    user = get_active_user_by_id(db, user_id)
    if user is None:
        return None
    confirmed = payload.get("mfa") is True
    if uses_authenticator(user):
        if not confirmed or not user.totp_verified or not user.totp_secret_enc:
            return None
    # Conta de cliente aberta com o WhatsApp da loja fora do ar: vale so ate o numero ser confirmado
    elif not confirmed and user.phone_verified_at is not None:
        return None

    # Trocar a senha ou o 2FA derruba as sessoes antigas
    token_auth_ver = payload.get("auth_ver")
    if not token_auth_ver or not hmac.compare_digest(
        str(token_auth_ver), compute_auth_version(user)
    ):
        return None

    request.state.session_mfa_verified = confirmed
    request.state.session_jti = payload.get("jti")
    return user


def get_current_user(
    user: User | None = Depends(get_current_user_optional),
) -> User:
    if user is None:
        raise AuthenticationError("Entre na sua conta para continuar.")
    return user


def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """So passa administrador que confirmou o 2FA nesta sessao."""
    if not is_admin_role(current_user.role):
        raise AuthorizationError("Só o administrador pode fazer isso.")
    if not current_user.totp_verified:
        raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
    return current_user


def require_permission(permission: str):
    """Exige 2FA e uma permissao especifica para entrar na rota."""

    def _checker(current_user: User = Depends(get_current_user)) -> User:
        if not user_has_permission(current_user, permission):
            raise AuthorizationError(
                f"Permissão insuficiente no backend ({permission}).",
                details={"required_permission": permission, "role": current_user.role},
            )
        if not current_user.totp_verified:
            raise AuthenticationError("Autenticação em 2 fatores (MFA) obrigatória.")
        return current_user

    return _checker


def extract_website_stepup_token(request: Request) -> str | None:
    """Extrai o token da porta de Configuracoes (os nomes tecnicos ainda dizem Website)."""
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
    """Retorna True e timestamp exp se o usuario abriu Configuracoes com 2FA nesta sessao."""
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
    # A porta aberta vale apenas para a sessao que digitou o codigo
    if not hmac.compare_digest(str(payload.get("sid") or ""), current_session_jti(request)):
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
    """Porta de Configuracoes: sem o codigo 2FA, nada ali e lido nem alterado."""
    unlocked, _exp = is_website_stepup_unlocked(
        request, current_user=current_user, settings=settings, db=db
    )
    if not unlocked:
        raise AuthorizationError(
            "Digite o código do 2FA para abrir Configurações.",
            details={"code": "WEBSITE_2FA_REQUIRED", "module": "website"},
        )
    return current_user


def require_settings_admin(
    admin: User = Depends(require_admin),
    _door: User = Depends(require_website_stepup_2fa),
) -> User:
    """Integracoes e IA: so o administrador, com Configuracoes aberta por 2FA."""
    return admin


def current_session_jti(request: Request) -> str:
    """Identificador da sessao autenticada; exige que uma dependencia de usuario ja tenha rodado."""
    jti = getattr(request.state, "session_jti", None)
    if not isinstance(jti, str) or not jti:
        raise AuthenticationError("Sessão inválida. Entre novamente para continuar.")
    return jti


def extract_mercadopago_stepup_token(request: Request) -> str | None:
    """Extrai token step-up 2FA para configuracao sensivel do Mercado Pago."""
    header_tok = (request.headers.get(MERCADOPAGO_2FA_HEADER_NAME) or "").strip()
    if header_tok:
        return header_tok
    cookie_tok = (request.cookies.get(MERCADOPAGO_2FA_COOKIE_NAME) or "").strip()
    return cookie_tok or None


def is_mercadopago_stepup_unlocked(
    request: Request,
    *,
    current_user: User,
    settings: Settings,
    db: Session,
) -> tuple[bool, int | None]:
    """Retorna True e timestamp exp se o admin desbloqueou a configuracao Mercado Pago com 2FA."""
    if not current_user.totp_verified or not current_user.totp_secret_enc:
        return False, None
    token = extract_mercadopago_stepup_token(request)
    if not token:
        return False, None
    payload = verify_stepup_token(
        token,
        expected_purpose="mercadopago_manage",
        settings=settings,
        db=db,
    )
    if payload is None or payload.get("sub") != current_user.id:
        return False, None
    # O desbloqueio vale apenas para a sessao que digitou o codigo 2FA
    if not hmac.compare_digest(str(payload.get("sid") or ""), current_session_jti(request)):
        return False, None
    if not hmac.compare_digest(
        str(payload.get("auth_ver") or ""), compute_auth_version(current_user)
    ):
        return False, None
    exp = payload.get("exp")
    return True, (int(exp) if isinstance(exp, int) else None)


def require_mercadopago_stepup_2fa(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(require_admin),
) -> User:
    """Exige desbloqueio Step-Up 2FA ativo para configurar credenciais e modo real do Mercado Pago."""
    unlocked, _exp = is_mercadopago_stepup_unlocked(
        request, current_user=current_user, settings=settings, db=db
    )
    if not unlocked:
        raise AuthorizationError(
            "Autenticação de dois fatores (2FA) exigida antes de configurar o Mercado Pago.",
            details={"code": "MERCADOPAGO_2FA_REQUIRED", "module": "mercadopago"},
        )
    return current_user


def get_optional_cart_token(request: Request) -> str | None:
    return request.cookies.get(CART_COOKIE_NAME) or request.headers.get(CART_HEADER_NAME)


def require_site_chat(feature: str = "enabled") -> Callable[..., None]:
    """Fecha a rota quando a loja desligou o chat do site, ou a foto ou o audio dele."""

    def _check(db: Session = Depends(get_db)) -> None:
        check_site_chat(db, feature)

    return _check


def channel_transports(request: Request) -> dict[str, Any]:
    """Conexoes trocadas nos testes; em uso real ficam vazias."""
    state = request.app.state
    return {
        "transport": getattr(state, "wuzapi_http_transport", None),
        "meta_transport": getattr(state, "meta_whatsapp_transport", None),
        "evolution_transport": getattr(state, "evolution_http_transport", None),
    }


def audit_context(request: Request) -> dict[str, str | None]:
    """Identificador da requisicao e IP para a trilha de auditoria."""
    return {
        "request_id": getattr(request.state, "request_id", None),
        "ip_address": request.app.state.resolve_client_ip(request),
    }


def attempt_store(request: Request, settings: Settings) -> dict[str, Any]:
    """Onde os erros de senha e codigo sao contados. Em producao, so no Redis, que vale para todos os processos."""
    return {
        "redis_client": getattr(request.app.state, "redis_client", None),
        "allow_memory_fallback": settings.app_env != "production",
    }


def refuse_while_waiting(scope: str, store: dict[str, Any]) -> None:
    """Quem errou demais espera antes de tentar de novo, mesmo que agora acerte."""
    wait = check_attempt_cooldown(scope, **store)
    if wait > 0:
        raise AuthenticationError(
            "Limite de tentativas temporariamente bloqueado. "
            f"Aguarde {format_cooldown_pt(wait)} antes de tentar novamente."
        )


def require_fresh_second_factor(
    request: Request,
    db: Session,
    settings: Settings,
    user: User,
    code: str,
    *,
    failed_action: str | None = None,
    allow_same_step: bool = False,
) -> None:
    """Exige um codigo 2FA ainda nao usado, com espera crescente a cada erro.

    Todo lugar que pede o 2FA passa por aqui, e por isso os erros somam na mesma conta: nao
    adianta alternar entre o login e outra tela para ganhar mais tentativas.
    `allow_same_step` aceita o codigo que acabou de ser usado no login.
    """
    store, scope = attempt_store(request, settings), f"2fa:{user.id}"
    refuse_while_waiting(scope, store)
    if verify_user_second_factor(
        db, user=user, code=code, settings=settings, allow_same_step=allow_same_step
    ):
        clear_failed_attempts(scope, **store)
        return
    if failed_action is not None:
        record_audit_log(
            db,
            action=failed_action,
            entity_type="user",
            entity_id=user.id,
            actor_user=user,
            **audit_context(request),
            commit=True,
        )
    failures, wait = record_failed_attempt(scope, **store)
    if wait > 0:
        raise AuthenticationError(
            f"Código 2FA inválido ou já utilizado. Você errou {failures} vezes: "
            f"aguarde {format_cooldown_pt(wait)} para tentar novamente."
        )
    raise AuthenticationError(TWO_FACTOR_INVALID_ERROR_MSG)
