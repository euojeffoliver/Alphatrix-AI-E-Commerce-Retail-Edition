"""Conexao da loja com o Mercado Pago: autorizacao, credenciais, renovacao do token e situacao no painel."""

from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import logging
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import MercadoPagoConnection, User
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
    ResourceNotFoundError,
)
from app.logging_config import redact_sensitive_text
from app.services.mercadopago_account import (
    account_label,
    apply_due_account_change,
    as_utc,
    consume_oauth_state,
    create_oauth_state,
    get_active_mp_connection,
    install_connection,
    list_known_connections,
    serialize_pending_change,
)
from app.services.owner_alerts import notify_owner
from app.services.public_address_service import is_local_host
from app.services.security import decrypt_secret, encrypt_secret
from app.services.store_config_service import get_store_settings_snapshot

logger = logging.getLogger(__name__)

_MP_AUTH_URL = "https://auth.mercadopago.com/authorization"
MP_API_BASE = "https://api.mercadopago.com"
_ALLOWED_OAUTH_RETURN_PATHS = frozenset({"/admin"})
# O token vale 180 dias; renovar com folga da tempo de reconectar se a renovacao falhar
_TOKEN_RENEW_BEFORE = timedelta(days=30)
# Contas substituidas guardam o token por este prazo para confirmar pagamentos, estornos e contestacoes
_OLD_TOKEN_RETENTION = timedelta(days=90)
_MAX_PAYMENT_LOOKUP_ACCOUNTS = 5
_TOKEN_REFRESH_LOCK = threading.Lock()
_LAST_HOURLY_MAINTENANCE = -3600.0
_PUBLIC_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{6,255}$")


def is_local_url(raw_url: str | None) -> bool:
    """Endereco que so abre neste computador ou no Wi-Fi da loja: o Mercado Pago recusa como aviso."""
    host = (urlparse((raw_url or "").strip()).hostname or "").strip().lower()
    return "." not in host.strip(".") or host.endswith((".local", ".localhost", ".internal")) or is_local_host(host)


def _clean_and_validate_public_key(raw_pk: str | None, *, sandbox_enabled: bool) -> str | None:
    cleaned = (raw_pk or "").strip()
    if not cleaned:
        return None
    if not _PUBLIC_KEY_RE.fullmatch(cleaned):
        raise DomainValidationError(
            "Public Key do Mercado Pago contém caracteres inválidos (esperado formato APP_USR-... ou TEST-...)."
        )
    if not sandbox_enabled and cleaned.upper().startswith("TEST-"):
        raise DomainValidationError(
            "A Public Key informada começa com TEST- (exclusiva de Sandbox). Use a Public Key de Produção (APP_USR-...) ou marque Modo Sandbox."
        )
    return cleaned


def _mask_secret_tail(val: str) -> str:
    clean = (val or "").strip()
    if len(clean) <= 6:
        return "******" if clean else ""
    return f"{clean[:4]}...{clean[-4:]}"


def _build_pkce_pair() -> tuple[str, str]:
    """Gera code_verifier e code_challenge S256 para OAuth2 PKCE no Mercado Pago."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _require_mp_oauth_credentials(settings: Settings) -> tuple[str, str]:
    if (
        not settings.is_mercadopago_oauth_configured
        or settings.mercadopago_client_secret is None
    ):
        raise ConfigurationError(
            "Credenciais OAuth do aplicativo Mercado Pago não configuradas no servidor (.env: MERCADOPAGO_CLIENT_ID e MERCADOPAGO_CLIENT_SECRET).",
            details={"env_vars": ["MERCADOPAGO_CLIENT_ID", "MERCADOPAGO_CLIENT_SECRET"]},
        )
    return (
        str(settings.mercadopago_client_id).strip(),
        settings.mercadopago_client_secret.get_secret_value().strip(),
    )


def is_mercadopago_checkout_ready(db: Session) -> dict[str, Any]:
    """Resumo leve para templates de loja verificarem se o checkout Online/Sandbox MP esta ativo."""
    conn = get_active_mp_connection(db)
    if conn is None or not conn.checkout_enabled:
        return {
            "ready": False,
            "sandbox_enabled": True,
            "simulated": False,
            "connection_mode": None,
            "collector_label": "",
            "public_key": None,
        }
    return {
        "ready": True,
        "sandbox_enabled": bool(conn.sandbox_enabled),
        "simulated": conn.connection_mode == "local_sandbox",
        "connection_mode": conn.connection_mode,
        "collector_label": conn.collector_nickname or conn.collector_email or "Conta Mercado Pago",
        "public_key": conn.public_key,
    }


def resolve_oauth_redirect_uri(settings: Settings, *, fallback: str) -> str:
    """URL de retorno fixa: em producao nunca vem do cabecalho Host da requisicao."""
    if settings.mercadopago_redirect_uri:
        return settings.mercadopago_redirect_uri
    if settings.app_domain:
        return f"https://{settings.app_domain.strip()}{urlparse(fallback).path}"
    return fallback


def build_mercadopago_authorize_url(
    db: Session,
    settings: Settings,
    *,
    user_id: int,
    session_jti: str,
    redirect_uri: str,
    return_to: str = "/admin",
    sandbox: bool = True,
) -> str:
    """Gera a URL de login do Mercado Pago com PKCE e state de uso unico guardado no servidor."""
    client_id, _ = _require_mp_oauth_credentials(settings)
    code_verifier, code_challenge = _build_pkce_pair()
    state = create_oauth_state(
        db,
        settings,
        user_id=user_id,
        session_jti=session_jti,
        code_verifier=code_verifier,
        redirect_uri=redirect_uri,
        return_to=return_to if return_to in _ALLOWED_OAUTH_RETURN_PATHS else "/admin",
        # Em producao nao ha conexao de teste
        sandbox=sandbox and settings.app_env != "production",
    )
    params = {
        "client_id": client_id,
        "response_type": "code",
        "platform_id": (settings.mercadopago_platform_id or "mp").strip(),
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{_MP_AUTH_URL}?{urlencode(params)}"


def _fetch_mp_user_profile(
    client: httpx.Client,
    access_token: str,
) -> dict[str, Any]:
    """Consulta dados basicos da conta Mercado Pago conectada (`/users/me`)."""
    resp = client.get(
        f"{MP_API_BASE}/users/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if resp.status_code >= 400:
        return {}
    return resp.json() if resp.content else {}


def _exchange_oauth_code(
    settings: Settings,
    pending: Any,
    *,
    code: str,
    code_verifier: str,
    transport: httpx.BaseTransport | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Troca o codigo pelas credenciais e consulta de quem e a conta."""
    client_id, client_secret = _require_mp_oauth_credentials(settings)
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            tok_resp = client.post(
                f"{MP_API_BASE}/oauth/token",
                json={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code.strip(),
                    "code_verifier": code_verifier,
                    "redirect_uri": pending.redirect_uri,
                    # Pede credenciais de teste ao conectar em modo Sandbox
                    **({"test_token": "true"} if pending.sandbox else {}),
                },
            )
            if tok_resp.status_code >= 400:
                raise ExternalServiceError(
                    "Mercado Pago recusou a troca do código OAuth.",
                    details={"status_code": tok_resp.status_code},
                )
            tok_data = tok_resp.json()
            access_token = str(tok_data.get("access_token") or "").strip()
            if not access_token:
                raise ExternalServiceError("Mercado Pago não retornou access_token válido.")
            return tok_data, _fetch_mp_user_profile(client, access_token)
    except ExternalServiceError:
        raise
    except Exception as exc:
        raise ExternalServiceError(f"Erro ao conectar ao OAuth do Mercado Pago: {exc}") from exc


def complete_mercadopago_oauth_callback(
    db: Session,
    settings: Settings,
    *,
    code: str,
    state: str,
    admin_user: User,
    session_jti: str,
    audit_ctx: dict[str, str | None] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Volta do login do Mercado Pago: troca o codigo pelos tokens e liga a conta."""
    # O state so e emitido apos o 2FA da aba; preso a sessao, ele carrega essa prova ate aqui
    pending = consume_oauth_state(db, state=state, user_id=admin_user.id, session_jti=session_jti)
    code_verifier = decrypt_secret(pending.code_verifier_enc, settings)
    if not code_verifier:
        raise AuthorizationError("Falha ao validar PKCE code_verifier da sessão OAuth.")
    tok_data, profile = _exchange_oauth_code(
        settings, pending, code=code, code_verifier=code_verifier, transport=transport
    )

    refresh_token = str(tok_data.get("refresh_token") or "").strip()
    expires_in = int(tok_data.get("expires_in") or 15552000)
    is_test_account = tok_data.get("live_mode") is False
    if is_test_account and settings.app_env == "production":
        raise DomainValidationError(
            "O Mercado Pago devolveu credenciais de teste. Autorize com a conta real da loja."
        )
    sandbox = True if is_test_account else pending.sandbox
    mp_user_id = str(tok_data.get("user_id") or profile.get("id") or "").strip()
    if not mp_user_id:
        raise ExternalServiceError("O Mercado Pago não informou qual conta foi autorizada.")

    conn = MercadoPagoConnection(
        connection_mode="oauth_sandbox" if sandbox else "oauth_production",
        mp_user_id=mp_user_id,
        collector_email=str(profile.get("email") or "").strip() or None,
        collector_nickname=str(profile.get("nickname") or "").strip() or None,
        public_key=str(tok_data.get("public_key") or "").strip() or None,
        access_token_enc=encrypt_secret(str(tok_data["access_token"]).strip(), settings),
        refresh_token_enc=encrypt_secret(refresh_token, settings) if refresh_token else None,
        token_expires_at=utc_now() + timedelta(seconds=max(60, expires_in - 120)),
        sandbox_enabled=sandbox,
        checkout_enabled=True,
        connected_by_user_id=admin_user.id,
        last_sync_at=utc_now(),
        last_error=None,
    )
    install_connection(
        db,
        settings,
        conn,
        admin_user=admin_user,
        action="mercadopago.oauth_connected",
        after_data={
            "mode": conn.connection_mode,
            "mp_user_id": mp_user_id,
            "collector_email": conn.collector_email,
            "sandbox_enabled": sandbox,
        },
        audit_ctx=audit_ctx,
    )
    return {
        **get_mercadopago_status(db, settings),
        "return_to": pending.return_to,
    }


def connect_mercadopago_local_sandbox(
    db: Session,
    settings: Settings,
    *,
    collector_email: str | None = None,
    store_label: str | None = None,
    admin_user: User,
    audit_ctx: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Ativa projecao Sandbox local imediata para testes sem credenciais externas (bloqueado em prod)."""
    if settings.app_env == "production":
        raise DomainValidationError(
            "O simulador Sandbox local não pode ser ativado em produção. Conecte via OAuth2 oficial do Mercado Pago."
        )

    store_cfg = get_store_settings_snapshot(db, settings=settings)
    clean_email = (collector_email or admin_user.email or "sandbox@mercadopago.test").strip()
    clean_nick = (store_label or f"SANDBOX-{store_cfg.get('store_name', 'ALPHATRIX')[:18].upper()}").strip()

    conn = MercadoPagoConnection(
        connection_mode="local_sandbox",
        mp_user_id=f"SBX-{secrets.token_hex(4).upper()}",
        collector_email=clean_email,
        collector_nickname=clean_nick[:120],
        public_key=f"TEST-PUB-{secrets.token_hex(6).upper()}",
        access_token_enc=encrypt_secret(f"LOCAL-SANDBOX-{secrets.token_hex(12)}", settings),
        sandbox_enabled=True,
        checkout_enabled=True,
        connected_by_user_id=admin_user.id,
        last_sync_at=utc_now(),
        last_error=None,
    )
    install_connection(
        db,
        settings,
        conn,
        admin_user=admin_user,
        action="mercadopago.local_sandbox_connected",
        after_data={"mode": "local_sandbox", "collector_email": clean_email},
        audit_ctx=audit_ctx,
    )
    return get_mercadopago_status(db, settings)


def is_manual_token_allowed(db: Session, settings: Settings) -> bool:
    """O formulario de colar token fecha sozinho depois que a loja reconecta pelo OAuth."""
    if settings.mercadopago_manual_token_enabled is not None:
        return settings.mercadopago_manual_token_enabled
    conn = get_active_mp_connection(db)
    return not (
        settings.is_mercadopago_oauth_configured
        and conn is not None
        and conn.connection_mode.startswith("oauth_")
    )


def _check_manual_token(settings: Settings, token: str, *, sandbox_enabled: bool) -> bool:
    """Formato do token e ambiente certo. Devolve se e uma conta de teste."""
    if len(token) < 10 or any(ch.isspace() for ch in token):
        raise DomainValidationError("Access Token do Mercado Pago inválido.")
    is_test_token = token.upper().startswith("TEST-")
    if not sandbox_enabled and is_test_token:
        raise DomainValidationError(
            "Tokens iniciados com TEST- são exclusivos de Sandbox. Informe um Access Token de Produção (APP_USR-...) ou ative o Modo Sandbox."
        )
    if settings.app_env == "production" and (sandbox_enabled or is_test_token):
        raise DomainValidationError(
            "Em ambiente de produção (APP_ENV=production), apenas credenciais reais de Produção (APP_USR-...) são permitidas."
        )
    return is_test_token or bool(sandbox_enabled)


def _token_owner(token: str, *, transport: httpx.BaseTransport | None) -> dict[str, Any]:
    """Pergunta ao Mercado Pago de quem e o token. Token recusado nao entra."""
    try:
        with httpx.Client(timeout=12.0, transport=transport) as client:
            resp = client.get(
                f"{MP_API_BASE}/users/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code in {401, 403}:
                raise AuthorizationError("Mercado Pago recusou o Access Token informado (401/403).")
            if resp.status_code >= 400:
                raise ExternalServiceError(
                    "Mercado Pago retornou erro ao validar o Access Token.",
                    details={"status_code": resp.status_code},
                )
            return resp.json() if resp.content else {}
    except (AuthorizationError, ExternalServiceError):
        raise
    except (httpx.HTTPError, ValueError) as exc:
        safe_err = redact_sensitive_text(str(exc))
        raise ExternalServiceError(
            f"Não foi possível validar o token na API Mercado Pago: {safe_err}"
        ) from exc


def connect_mercadopago_sandbox_token(
    db: Session,
    settings: Settings,
    *,
    access_token: str,
    public_key: str | None = None,
    webhook_secret: str | None = None,
    sandbox_enabled: bool = False,
    admin_user: User,
    audit_ctx: dict[str, str | None] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Liga a conta com o token colado no painel, depois de testar com o Mercado Pago."""
    if not is_manual_token_allowed(db, settings):
        raise DomainValidationError(
            "Esta loja já usa a conexão oficial do Mercado Pago. Use o botão Entrar com Mercado Pago.",
            details={"code": "MANUAL_TOKEN_DISABLED"},
        )
    token = access_token.strip()
    is_sandbox = _check_manual_token(settings, token, sandbox_enabled=sandbox_enabled)
    cleaned_public_key = _clean_and_validate_public_key(public_key, sandbox_enabled=is_sandbox)
    profile = _token_owner(token, transport=transport)
    mp_user_id = str(profile.get("id") or "").strip()
    if not mp_user_id:
        raise ExternalServiceError("O Mercado Pago não informou a qual conta o token pertence.")

    default_nick = "Sandbox Mercado Pago" if is_sandbox else "Mercado Pago Produção"
    cleaned_wh_secret = (webhook_secret or "").strip() or None
    conn = MercadoPagoConnection(
        connection_mode="sandbox_token" if is_sandbox else "production_token",
        mp_user_id=mp_user_id,
        collector_email=str(profile.get("email") or admin_user.email or "").strip() or None,
        collector_nickname=str(profile.get("nickname") or default_nick).strip()[:120],
        public_key=cleaned_public_key,
        access_token_enc=encrypt_secret(token, settings),
        sandbox_enabled=is_sandbox,
        checkout_enabled=True,
        webhook_secret_enc=(
            encrypt_secret(cleaned_wh_secret, settings) if cleaned_wh_secret else None
        ),
        connected_by_user_id=admin_user.id,
        last_sync_at=utc_now(),
        last_error=None,
    )
    install_connection(
        db,
        settings,
        conn,
        admin_user=admin_user,
        action="mercadopago.token_connected",
        after_data={
            "mode": conn.connection_mode,
            "mp_user_id": mp_user_id,
            "sandbox_enabled": is_sandbox,
            "has_public_key": bool(cleaned_public_key),
            "has_webhook_secret": bool(cleaned_wh_secret),
        },
        audit_ctx=audit_ctx,
    )
    return get_mercadopago_status(db, settings)


connect_mercadopago_token = connect_mercadopago_sandbox_token


def update_mercadopago_settings(
    db: Session,
    settings: Settings,
    *,
    sandbox_enabled: bool | None = None,
    checkout_enabled: bool | None = None,
    public_key: str | None = None,
    webhook_secret: str | None = None,
    admin_user: User,
    audit_ctx: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Muda as opcoes do pagamento sem perder os tokens."""
    conn = get_active_mp_connection(db)
    if conn is None:
        raise ResourceNotFoundError("Conecte uma conta Mercado Pago antes de ajustar as opções.")

    plain_tok = decrypt_secret(conn.access_token_enc, settings)
    target_sandbox = bool(conn.sandbox_enabled) if sandbox_enabled is None else bool(sandbox_enabled)

    if sandbox_enabled is not None:
        if conn.connection_mode == "local_sandbox" and not target_sandbox:
            raise DomainValidationError(
                "O simulador Sandbox local não pode cobrar em produção. Salve suas credenciais reais (APP_USR-...) ou conecte via OAuth2 oficial."
            )
        if not target_sandbox and plain_tok.upper().startswith("TEST-"):
            raise DomainValidationError(
                "O Access Token atual começa com TEST- (exclusivo de Sandbox). Informe um Access Token de Produção (APP_USR-...) para cobrar em modo real."
            )
        if settings.app_env == "production" and target_sandbox:
            raise DomainValidationError(
                "Não é permitido ativar Modo Sandbox quando APP_ENV=production."
            )

        effective_pk_check = (
            public_key if public_key is not None else conn.public_key
        )
        if not target_sandbox and (effective_pk_check or "").strip().upper().startswith("TEST-"):
            raise DomainValidationError(
                "A Public Key configurada começa com TEST- (exclusiva de Sandbox). Atualize para a Public Key de Produção (APP_USR-...)."
            )

        conn.sandbox_enabled = target_sandbox
        if conn.connection_mode.startswith("oauth_"):
            conn.connection_mode = "oauth_sandbox" if conn.sandbox_enabled else "oauth_production"
        elif conn.connection_mode in {"sandbox_token", "production_token"}:
            conn.connection_mode = "sandbox_token" if conn.sandbox_enabled else "production_token"

    if public_key is not None:
        conn.public_key = _clean_and_validate_public_key(
            public_key, sandbox_enabled=bool(conn.sandbox_enabled)
        )

    if checkout_enabled is not None:
        conn.checkout_enabled = bool(checkout_enabled)

    if webhook_secret is not None and webhook_secret.strip():
        conn.webhook_secret_enc = encrypt_secret(webhook_secret.strip(), settings)

    record_audit_log(
        db,
        action="mercadopago.settings_updated",
        entity_type="mercadopago_connection",
        entity_id=conn.id,
        actor_user=admin_user,
        after_data={
            "sandbox_enabled": conn.sandbox_enabled,
            "checkout_enabled": conn.checkout_enabled,
            "mode": conn.connection_mode,
            "has_public_key": bool(conn.public_key),
            "webhook_signature_changed": bool(webhook_secret and webhook_secret.strip()),
        },
        **(audit_ctx or {}),
    )
    db.commit()
    return get_mercadopago_status(db, settings)


def disconnect_mercadopago(
    db: Session,
    settings: Settings,
    *,
    admin_user: User,
    audit_ctx: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Desconecta a conta Mercado Pago ativa e limpa tokens locais criptografados."""
    active_conns = db.scalars(
        select(MercadoPagoConnection).where(MercadoPagoConnection.is_active.is_(True))
    ).all()
    for conn in active_conns:
        conn.is_active = False
        conn.checkout_enabled = False
        conn.access_token_enc = ""
        conn.refresh_token_enc = None
    record_audit_log(
        db,
        action="mercadopago.disconnected",
        entity_type="mercadopago_connection",
        entity_id=active_conns[0].id if active_conns else None,
        actor_user=admin_user,
        **(audit_ctx or {}),
    )
    db.commit()
    if active_conns and active_conns[0].connection_mode != "local_sandbox":
        notify_owner(
            db,
            settings,
            subject="Conta do Mercado Pago desconectada",
            body=(
                f"A loja parou de receber pela conta {account_label(active_conns[0])}.\n"
                f"Desconectada por: {admin_user.email}\n\n"
                "Se não foi você, reconecte a conta e troque a senha e o 2FA do Admin."
            ),
        )
    return get_mercadopago_status(db, settings)


def get_mercadopago_status(db: Session, settings: Settings) -> dict[str, Any]:
    """O que a tela mostra da conta ligada. Nenhum segredo sai daqui."""
    conn = get_active_mp_connection(db)
    shared = {
        "manual_token_allowed": is_manual_token_allowed(db, settings),
        "pending_change": serialize_pending_change(db, settings),
        "owner_alert_configured": settings.is_owner_email_configured,
    }
    if conn is None:
        return {
            **shared,
            "oauth_configured": settings.is_mercadopago_oauth_configured,
            "connected": False,
            "connection_mode": None,
            "sandbox_enabled": settings.mercadopago_sandbox_mode,
            "checkout_enabled": False,
            "is_checkout_ready": False,
            "mp_user_id": None,
            "collector_email": None,
            "collector_nickname": None,
            "public_key": None,
            "has_webhook_secret": settings.mercadopago_webhook_secret is not None,
            "access_token_masked": None,
            "local_sandbox_allowed": settings.app_env != "production",
            "last_sync_at": None,
            "last_error": None,
        }

    plain_tok = decrypt_secret(conn.access_token_enc, settings)
    return {
        **shared,
        "should_reconnect_with_oauth": (
            settings.is_mercadopago_oauth_configured
            and conn.connection_mode in {"production_token", "sandbox_token"}
        ),
        "token_expires_at": as_utc(conn.token_expires_at).isoformat() if conn.token_expires_at else None,
        "token_renews_automatically": bool(conn.refresh_token_enc),
        "oauth_configured": settings.is_mercadopago_oauth_configured,
        "connected": True,
        "connection_mode": conn.connection_mode,
        "sandbox_enabled": bool(conn.sandbox_enabled),
        "checkout_enabled": bool(conn.checkout_enabled),
        "is_checkout_ready": bool(conn.checkout_enabled),
        "mp_user_id": conn.mp_user_id,
        "collector_email": conn.collector_email,
        "collector_nickname": conn.collector_nickname,
        "public_key": conn.public_key,
        "public_key_masked": _mask_secret_tail(conn.public_key or "") or None,
        "has_public_key": bool(conn.public_key),
        "has_webhook_secret": bool(conn.webhook_secret_enc or settings.mercadopago_webhook_secret),
        "access_token_masked": "Salvo ✓" if plain_tok else None,
        "local_sandbox_allowed": settings.app_env != "production",
        "last_sync_at": conn.last_sync_at.isoformat() if conn.last_sync_at else None,
        "last_error": conn.last_error,
    }


def _expires_within(conn: MercadoPagoConnection, margin: timedelta) -> bool:
    return conn.token_expires_at is not None and as_utc(conn.token_expires_at) <= utc_now() + margin


def _refresh_oauth_token(
    db: Session,
    settings: Settings,
    conn: MercadoPagoConnection,
    *,
    margin: timedelta,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Renova o token uma vez por vez: cada renovacao invalida o refresh token anterior."""
    client_id, client_secret = _require_mp_oauth_credentials(settings)
    with _TOKEN_REFRESH_LOCK:
        locked = db.scalar(
            select(MercadoPagoConnection)
            .where(MercadoPagoConnection.id == conn.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        refresh_token = decrypt_secret(locked.refresh_token_enc, settings) if locked else ""
        if not refresh_token or not _expires_within(locked, margin):
            db.commit()
            return  # outro processo ja renovou

        failure: str | None = None
        data: dict[str, Any] = {}
        try:
            with httpx.Client(timeout=15.0, transport=transport) as client:
                resp = client.post(
                    f"{MP_API_BASE}/oauth/token",
                    json={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                )
            if resp.status_code >= 400:
                failure = f"HTTP {resp.status_code}"
            else:
                data = resp.json()
                if not str(data.get("access_token") or "").strip():
                    failure = "resposta sem access_token"
        except (httpx.HTTPError, ValueError) as exc:
            failure = type(exc).__name__

        if failure is None:
            locked.access_token_enc = encrypt_secret(str(data["access_token"]).strip(), settings)
            if data.get("refresh_token"):
                locked.refresh_token_enc = encrypt_secret(str(data["refresh_token"]), settings)
            expires_in = int(data.get("expires_in") or 15552000)
            locked.token_expires_at = utc_now() + timedelta(seconds=max(60, expires_in - 120))
            locked.last_error = None
            record_audit_log(
                db,
                action="mercadopago.token_refreshed",
                entity_type="mercadopago_connection",
                entity_id=locked.id,
                actor_channel="system",
            )
            db.commit()
            return

        first_failure = locked.last_error is None
        locked.last_error = f"A renovação do acesso ao Mercado Pago falhou ({failure}). Reconecte a conta."
        logger.warning("Renovacao do token Mercado Pago falhou: %s", failure)
        db.commit()
    if first_failure and locked.is_active:
        notify_owner(
            db,
            settings,
            subject="Reconecte o Mercado Pago da loja",
            body=(
                f"Não conseguimos renovar o acesso à conta {account_label(locked)}.\n"
                f"O acesso atual vale até {as_utc(locked.token_expires_at):%d/%m/%Y}. Depois disso a loja "
                "deixa de receber pagamentos online. Entre no Admin e conecte a conta de novo."
            ),
        )


def get_valid_access_token(
    db: Session,
    settings: Settings,
    conn: MercadoPagoConnection,
    *,
    transport: httpx.BaseTransport | None = None,
) -> str:
    margin = timedelta(seconds=60)
    if (
        conn.connection_mode.startswith("oauth_")
        and conn.refresh_token_enc
        and settings.is_mercadopago_oauth_configured
        and _expires_within(conn, margin)
    ):
        _refresh_oauth_token(db, settings, conn, margin=margin, transport=transport)
    return decrypt_secret(conn.access_token_enc, settings)


def payment_connections(
    db: Session, settings: Settings, *, seller_hint: str | None = None
) -> list[MercadoPagoConnection]:
    """Contas que podem conhecer um pagamento: a indicada, a atual e as que a loja ja usou."""
    usable = [c for c in list_known_connections(db) if decrypt_secret(c.access_token_enc, settings)]
    usable.sort(key=lambda c: c.mp_user_id != seller_hint)  # ordenacao estavel
    return usable[:_MAX_PAYMENT_LOOKUP_ACCOUNTS]


def run_mercadopago_maintenance(
    db: Session, settings: Settings, *, transport: httpx.BaseTransport | None = None
) -> None:
    """Rotina periodica: conclui trocas vencidas, renova tokens e apaga credenciais sem uso."""
    apply_due_account_change(db, settings)

    global _LAST_HOURLY_MAINTENANCE
    if time.monotonic() - _LAST_HOURLY_MAINTENANCE < 3600:
        return
    _LAST_HOURLY_MAINTENANCE = time.monotonic()
    if settings.is_mercadopago_oauth_configured:
        for conn in list_known_connections(db):
            if conn.refresh_token_enc and _expires_within(conn, _TOKEN_RENEW_BEFORE):
                _refresh_oauth_token(
                    db, settings, conn, margin=_TOKEN_RENEW_BEFORE, transport=transport
                )
    # updated_at mantido: ele diz qual conta foi usada por ultimo
    db.execute(
        update(MercadoPagoConnection)
        .where(
            MercadoPagoConnection.is_active.is_(False),
            MercadoPagoConnection.access_token_enc != "",
            MercadoPagoConnection.updated_at < utc_now() - _OLD_TOKEN_RETENTION,
        )
        .values(
            access_token_enc="",
            refresh_token_enc=None,
            webhook_secret_enc=None,
            updated_at=MercadoPagoConnection.updated_at,
        ),
        # O SQLite devolve datas sem fuso, que o ORM nao conseguiria comparar em Python
        execution_options={"synchronize_session": False},
    )
    db.commit()
