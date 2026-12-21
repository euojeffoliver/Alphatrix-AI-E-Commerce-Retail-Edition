"""Integracao Mercado Pago: OAuth2 PKCE por lojista, Sandbox Checkout Pro e Webhooks."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import secrets
from typing import Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import (
    Customer,
    Inventory,
    MercadoPagoConnection,
    Order,
    PaymentTransaction,
    User,
    WebhookProcessedEvent,
)
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
    ResourceNotFoundError,
)
from app.services.security import (
    create_challenge_token,
    decrypt_secret,
    encrypt_secret,
    verify_challenge_token,
)
from app.services.staff_notifications import (
    build_checkout_pickup_message,
    build_courier_delivery_message,
    dispatch_staff_notification,
)
from app.services.store_config_service import get_store_settings_snapshot

logger = logging.getLogger(__name__)

_MP_AUTH_URL = "https://auth.mercadopago.com/authorization"
_MP_API_BASE = "https://api.mercadopago.com"
_ALLOWED_OAUTH_RETURN_PATHS = frozenset({"/admin", "/conectar-pagamentos"})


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


def get_active_mp_connection(db: Session) -> MercadoPagoConnection | None:
    """Retorna a conexao Mercado Pago ativa da instalacao, se houver."""
    return db.scalar(
        select(MercadoPagoConnection)
        .where(MercadoPagoConnection.is_active.is_(True))
        .order_by(MercadoPagoConnection.id.desc())
    )


def is_mercadopago_checkout_ready(db: Session) -> dict[str, Any]:
    """Resumo leve para templates de loja verificarem se o checkout Sandbox/MP esta ativo."""
    conn = get_active_mp_connection(db)
    if conn is None or not conn.checkout_enabled:
        return {
            "ready": False,
            "sandbox_enabled": True,
            "connection_mode": None,
            "collector_label": "",
        }
    return {
        "ready": True,
        "sandbox_enabled": bool(conn.sandbox_enabled),
        "connection_mode": conn.connection_mode,
        "collector_label": conn.collector_nickname or conn.collector_email or "Conta Mercado Pago",
    }


def _deactivate_existing_connections(db: Session) -> None:
    db.execute(
        update(MercadoPagoConnection)
        .where(MercadoPagoConnection.is_active.is_(True))
        .values(is_active=False)
    )


def build_mercadopago_authorize_url(
    settings: Settings,
    *,
    user_id: int,
    redirect_uri: str,
    return_to: str = "/admin",
    sandbox: bool = True,
) -> tuple[str, str]:
    """Gera URL de login OAuth2 + PKCE do Mercado Pago com state HMAC anti-CSRF."""
    client_id, _ = _require_mp_oauth_credentials(settings)
    safe_return = return_to if return_to in _ALLOWED_OAUTH_RETURN_PATHS else "/admin"
    code_verifier, code_challenge = _build_pkce_pair()
    state_token = create_challenge_token(
        user_id=user_id,
        purpose="mp_oauth_state",
        settings=settings,
        ttl_seconds=600,
        extra={
            "cv": encrypt_secret(code_verifier, settings),
            "sbx": bool(sandbox),
            "ret": safe_return,
        },
    )
    params = {
        "client_id": client_id,
        "response_type": "code",
        "platform_id": (settings.mercadopago_platform_id or "mp").strip(),
        "redirect_uri": redirect_uri,
        "state": state_token,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{_MP_AUTH_URL}?{urlencode(params)}", state_token


def _fetch_mp_user_profile(
    client: httpx.Client,
    access_token: str,
) -> dict[str, Any]:
    """Consulta dados basicos da conta Mercado Pago conectada (`/users/me`)."""
    resp = client.get(
        f"{_MP_API_BASE}/users/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    if resp.status_code >= 400:
        return {}
    return resp.json() if resp.content else {}


def complete_mercadopago_oauth_callback(
    db: Session,
    settings: Settings,
    *,
    code: str,
    state: str,
    admin_user: User,
    redirect_uri: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Troca authorization code por access/refresh token e vincula conta do lojista."""
    payload = verify_challenge_token(
        state,
        expected_purpose="mp_oauth_state",
        settings=settings,
        db=db,
        consume=True,
    )
    if payload is None or int(payload["sub"]) != admin_user.id:
        raise AuthorizationError("Parâmetro state do Mercado Pago OAuth inválido ou expirado.")

    extra = payload.get("extra") or {}
    code_verifier = decrypt_secret(str(extra.get("cv") or ""), settings)
    sandbox_flag = bool(extra.get("sbx", settings.mercadopago_sandbox_mode))
    raw_return = str(extra.get("ret") or "/admin")
    safe_return = raw_return if raw_return in _ALLOWED_OAUTH_RETURN_PATHS else "/admin"
    if not code_verifier:
        raise AuthorizationError("Falha ao validar PKCE code_verifier da sessão OAuth.")

    client_id, client_secret = _require_mp_oauth_credentials(settings)
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            tok_resp = client.post(
                f"{_MP_API_BASE}/oauth/token",
                json={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code.strip(),
                    "code_verifier": code_verifier,
                    "redirect_uri": redirect_uri,
                },
            )
            if tok_resp.status_code >= 400:
                raise ExternalServiceError(
                    "Mercado Pago recusou a troca do código OAuth.",
                    details={"status_code": tok_resp.status_code, "body": tok_resp.text[:300]},
                )
            tok_data = tok_resp.json()
            access_token = str(tok_data.get("access_token") or "").strip()
            if not access_token:
                raise ExternalServiceError("Mercado Pago não retornou access_token válido.")
            profile = _fetch_mp_user_profile(client, access_token)
    except ExternalServiceError:
        raise
    except Exception as exc:
        raise ExternalServiceError(f"Erro ao conectar ao OAuth do Mercado Pago: {exc}") from exc

    refresh_token = str(tok_data.get("refresh_token") or "").strip()
    expires_in = int(tok_data.get("expires_in") or 15552000)
    live_mode = tok_data.get("live_mode")
    if live_mode is False:
        sandbox_flag = True
    mode = "oauth_sandbox" if sandbox_flag else "oauth_production"

    mp_user_id = str(tok_data.get("user_id") or profile.get("id") or "").strip() or None
    collector_email = str(profile.get("email") or "").strip() or None
    collector_nickname = str(profile.get("nickname") or "").strip() or None
    public_key = str(tok_data.get("public_key") or "").strip() or None

    _deactivate_existing_connections(db)
    conn = MercadoPagoConnection(
        connection_mode=mode,
        mp_user_id=mp_user_id,
        collector_email=collector_email,
        collector_nickname=collector_nickname,
        public_key=public_key,
        access_token_enc=encrypt_secret(access_token, settings),
        refresh_token_enc=encrypt_secret(refresh_token, settings) if refresh_token else None,
        token_expires_at=utc_now() + timedelta(seconds=max(60, expires_in - 120)),
        sandbox_enabled=sandbox_flag,
        checkout_enabled=True,
        connected_by_user_id=admin_user.id,
        is_active=True,
        last_sync_at=utc_now(),
        last_error=None,
    )
    db.add(conn)
    db.flush()
    record_audit_log(
        db,
        action="mercadopago.oauth_connected",
        entity_type="mercadopago_connection",
        entity_id=conn.id,
        actor_user=admin_user,
        after_data={
            "mode": mode,
            "mp_user_id": mp_user_id,
            "collector_email": collector_email,
            "sandbox_enabled": sandbox_flag,
        },
    )
    db.commit()
    db.refresh(conn)
    return {
        **get_mercadopago_status(db, settings),
        "return_to": safe_return,
    }


def connect_mercadopago_local_sandbox(
    db: Session,
    settings: Settings,
    *,
    collector_email: str | None = None,
    store_label: str | None = None,
    admin_user: User,
) -> dict[str, Any]:
    """Ativa projecao Sandbox local imediata para testes sem credenciais externas (bloqueado em prod)."""
    if settings.app_env == "production":
        raise DomainValidationError(
            "O simulador Sandbox local não pode ser ativado em produção. Conecte via OAuth2 oficial do Mercado Pago."
        )

    store_cfg = get_store_settings_snapshot(db, settings=settings)
    clean_email = (collector_email or admin_user.email or "sandbox@mercadopago.test").strip()
    clean_nick = (store_label or f"SANDBOX-{store_cfg.get('store_name', 'ALPHATRIX')[:18].upper()}").strip()

    _deactivate_existing_connections(db)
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
        is_active=True,
        last_sync_at=utc_now(),
        last_error=None,
    )
    db.add(conn)
    db.flush()
    record_audit_log(
        db,
        action="mercadopago.local_sandbox_connected",
        entity_type="mercadopago_connection",
        entity_id=conn.id,
        actor_user=admin_user,
        after_data={"mode": "local_sandbox", "collector_email": clean_email},
    )
    db.commit()
    return get_mercadopago_status(db, settings)


def connect_mercadopago_sandbox_token(
    db: Session,
    settings: Settings,
    *,
    access_token: str,
    public_key: str | None = None,
    webhook_secret: str | None = None,
    sandbox_enabled: bool = True,
    admin_user: User,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Permite vincular manualmente Access Token Sandbox (`TEST-...`) validando na API Mercado Pago."""
    token = access_token.strip()
    if len(token) < 10:
        raise DomainValidationError("Access Token do Mercado Pago inválido.")

    profile: dict[str, Any] = {}
    try:
        with httpx.Client(timeout=12.0, transport=transport) as client:
            resp = client.get(
                f"{_MP_API_BASE}/users/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code in {401, 403}:
                raise AuthorizationError("Mercado Pago recusou o Access Token informado (401/403).")
            if resp.status_code < 400 and resp.content:
                profile = resp.json()
    except AuthorizationError:
        raise
    except Exception as exc:
        raise ExternalServiceError(f"Não foi possível validar o token na API Mercado Pago: {exc}") from exc

    is_sandbox = True if token.startswith("TEST-") else bool(sandbox_enabled)
    _deactivate_existing_connections(db)
    conn = MercadoPagoConnection(
        connection_mode="sandbox_token",
        mp_user_id=str(profile.get("id") or "").strip() or None,
        collector_email=str(profile.get("email") or admin_user.email or "").strip() or None,
        collector_nickname=str(profile.get("nickname") or "Sandbox Mercado Pago").strip(),
        public_key=(public_key or "").strip() or None,
        access_token_enc=encrypt_secret(token, settings),
        sandbox_enabled=is_sandbox,
        checkout_enabled=True,
        webhook_secret_enc=(
            encrypt_secret(webhook_secret.strip(), settings)
            if webhook_secret and webhook_secret.strip()
            else None
        ),
        connected_by_user_id=admin_user.id,
        is_active=True,
        last_sync_at=utc_now(),
        last_error=None,
    )
    db.add(conn)
    db.flush()
    record_audit_log(
        db,
        action="mercadopago.token_connected",
        entity_type="mercadopago_connection",
        entity_id=conn.id,
        actor_user=admin_user,
        after_data={"mode": "sandbox_token", "mp_user_id": conn.mp_user_id, "sandbox_enabled": is_sandbox},
    )
    db.commit()
    return get_mercadopago_status(db, settings)


def update_mercadopago_settings(
    db: Session,
    settings: Settings,
    *,
    sandbox_enabled: bool | None = None,
    checkout_enabled: bool | None = None,
    webhook_secret: str | None = None,
    admin_user: User,
) -> dict[str, Any]:
    """Atualiza preferencia Sandbox/Checkout do Mercado Pago sem perder tokens."""
    conn = get_active_mp_connection(db)
    if conn is None:
        raise ResourceNotFoundError("Conecte uma conta Mercado Pago antes de ajustar as opções.")

    if sandbox_enabled is not None:
        if conn.connection_mode in {"local_sandbox", "sandbox_token"} and not sandbox_enabled:
            raise DomainValidationError(
                "Para desligar o modo Sandbox e cobrar em produção, conecte via OAuth2 oficial do Mercado Pago."
            )
        conn.sandbox_enabled = bool(sandbox_enabled)
        if conn.connection_mode.startswith("oauth_"):
            conn.connection_mode = "oauth_sandbox" if conn.sandbox_enabled else "oauth_production"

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
        },
    )
    db.commit()
    return get_mercadopago_status(db, settings)


def disconnect_mercadopago(db: Session, settings: Settings, *, admin_user: User) -> dict[str, Any]:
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
    )
    db.commit()
    return get_mercadopago_status(db, settings)


def get_mercadopago_status(db: Session, settings: Settings) -> dict[str, Any]:
    """Retorna status consolidado (sem segredos) do vinculo Mercado Pago da loja."""
    conn = get_active_mp_connection(db)
    if conn is None:
        return {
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
        "has_webhook_secret": bool(conn.webhook_secret_enc or settings.mercadopago_webhook_secret),
        "access_token_masked": _mask_secret_tail(plain_tok),
        "local_sandbox_allowed": settings.app_env != "production",
        "last_sync_at": conn.last_sync_at.isoformat() if conn.last_sync_at else None,
        "last_error": conn.last_error,
    }


def list_payment_transactions(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(PaymentTransaction)
        .order_by(PaymentTransaction.created_at.desc(), PaymentTransaction.id.desc())
        .limit(max(1, min(limit, 100)))
    ).all()
    return [
        {
            "id": row.id,
            "provider": row.provider,
            "environment": row.environment,
            "order_id": row.order_id,
            "external_reference": row.external_reference,
            "preference_id": row.preference_id,
            "provider_payment_id": row.provider_payment_id,
            "payment_method": row.payment_method,
            "amount": f"{Decimal(row.amount):.2f}",
            "currency": row.currency,
            "status": row.status,
            "status_detail": row.status_detail,
            "checkout_url": row.checkout_url,
            "payer_email": row.payer_email,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def _get_valid_access_token(
    db: Session,
    settings: Settings,
    conn: MercadoPagoConnection,
    *,
    transport: httpx.BaseTransport | None = None,
) -> str:
    access_token = decrypt_secret(conn.access_token_enc, settings)
    refresh_token = decrypt_secret(conn.refresh_token_enc, settings)
    if (
        conn.connection_mode.startswith("oauth_")
        and conn.token_expires_at is not None
        and refresh_token
        and settings.is_mercadopago_oauth_configured
    ):
        exp = (
            conn.token_expires_at.replace(tzinfo=timezone.utc)
            if conn.token_expires_at.tzinfo is None
            else conn.token_expires_at
        )
        if exp <= utc_now() + timedelta(seconds=60):
            client_id, client_secret = _require_mp_oauth_credentials(settings)
            with httpx.Client(timeout=15.0, transport=transport) as client:
                resp = client.post(
                    f"{_MP_API_BASE}/oauth/token",
                    json={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                    },
                )
                if resp.status_code < 400:
                    data = resp.json()
                    new_tok = str(data.get("access_token") or "").strip()
                    if new_tok:
                        access_token = new_tok
                        conn.access_token_enc = encrypt_secret(new_tok, settings)
                        if data.get("refresh_token"):
                            conn.refresh_token_enc = encrypt_secret(
                                str(data["refresh_token"]), settings
                            )
                        expires_in = int(data.get("expires_in") or 15552000)
                        conn.token_expires_at = utc_now() + timedelta(
                            seconds=max(60, expires_in - 120)
                        )
                        db.commit()
    return access_token


def create_mercadopago_preference_for_order(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    payer_email: str,
    back_base_url: str,
    notification_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> PaymentTransaction:
    """Cria preferencia Mercado Pago Checkout Pro (Sandbox/Prod) e grava PaymentTransaction."""
    existing = db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.order_id == order.id)
    )
    if existing is not None:
        return existing

    conn = get_active_mp_connection(db)
    if conn is None or not conn.checkout_enabled:
        raise ConfigurationError(
            "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
        )

    env_name = "sandbox" if conn.sandbox_enabled else "production"

    if conn.connection_mode == "local_sandbox":
        pref_id = f"MP-SBX-PREF-{secrets.token_hex(5).upper()}"
        checkout_url = f"/checkout/mercadopago/sandbox/{order.order_number}"
        tx = PaymentTransaction(
            provider="mercadopago",
            environment="sandbox",
            order_id=order.id,
            external_reference=order.order_number,
            preference_id=pref_id,
            payment_method=order.payment_method,
            amount=Decimal(order.total_amount).quantize(Decimal("0.01")),
            currency="BRL",
            status="pending",
            status_detail="awaiting_sandbox_action",
            checkout_url=checkout_url,
            payer_email=payer_email,
            raw_metadata_json={
                "connection_mode": conn.connection_mode,
                "mp_user_id": conn.mp_user_id,
            },
            idempotency_key=order.idempotency_key,
        )
        db.add(tx)
        db.commit()
        db.refresh(tx)
        return tx

    access_token = _get_valid_access_token(db, settings, conn, transport=transport)
    if not access_token:
        raise ConfigurationError("Token de acesso do Mercado Pago indisponível.")

    items_payload = [
        {
            "id": it.product_sku,
            "title": it.product_name[:250],
            "quantity": int(it.quantity),
            "unit_price": float(Decimal(it.unit_price).quantize(Decimal("0.01"))),
            "currency_id": "BRL",
        }
        for it in order.items
    ]
    if Decimal(order.shipping_fee) > Decimal("0.00"):
        items_payload.append(
            {
                "id": "FRETE",
                "title": "Frete / Entrega",
                "quantity": 1,
                "unit_price": float(Decimal(order.shipping_fee).quantize(Decimal("0.01"))),
                "currency_id": "BRL",
            }
        )

    base = back_base_url.rstrip("/")
    pref_body: dict[str, Any] = {
        "items": items_payload,
        "external_reference": order.order_number,
        "payer": {"email": payer_email},
        "back_urls": {
            "success": f"{base}/checkout/mercadopago/retorno?order_number={order.order_number}&result=success",
            "pending": f"{base}/checkout/mercadopago/retorno?order_number={order.order_number}&result=pending",
            "failure": f"{base}/checkout/mercadopago/retorno?order_number={order.order_number}&result=failure",
        },
        "auto_return": "approved",
        "statement_descriptor": "ALPHATRIX",
    }
    if notification_url:
        pref_body["notification_url"] = notification_url

    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            resp = client.post(
                f"{_MP_API_BASE}/checkout/preferences",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=pref_body,
            )
            if resp.status_code >= 400:
                conn.last_error = f"HTTP {resp.status_code}: {resp.text[:250]}"
                db.commit()
                raise ExternalServiceError(
                    "Mercado Pago recusou a criação do checkout Sandbox.",
                    details={"status_code": resp.status_code, "body": resp.text[:250]},
                )
            pref_data = resp.json()
    except ExternalServiceError:
        raise
    except Exception as exc:
        conn.last_error = str(exc)[:250]
        db.commit()
        raise ExternalServiceError(f"Falha ao comunicar com Checkout Mercado Pago: {exc}") from exc

    pref_id = str(pref_data.get("id") or "").strip() or None
    checkout_url = (
        str(pref_data.get("sandbox_init_point") or pref_data.get("init_point") or "").strip()
        if conn.sandbox_enabled
        else str(pref_data.get("init_point") or pref_data.get("sandbox_init_point") or "").strip()
    )
    if not checkout_url:
        raise ExternalServiceError("Mercado Pago não retornou URL de pagamento (init_point).")

    conn.last_error = None
    conn.last_sync_at = utc_now()
    tx = PaymentTransaction(
        provider="mercadopago",
        environment=env_name,
        order_id=order.id,
        external_reference=order.order_number,
        preference_id=pref_id,
        payment_method=order.payment_method,
        amount=Decimal(order.total_amount).quantize(Decimal("0.01")),
        currency="BRL",
        status="pending",
        status_detail="preference_created",
        checkout_url=checkout_url,
        payer_email=payer_email,
        raw_metadata_json={
            "connection_mode": conn.connection_mode,
            "mp_user_id": conn.mp_user_id,
        },
        idempotency_key=order.idempotency_key,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


def verify_mercadopago_webhook_signature(
    *,
    x_signature: str | None,
    x_request_id: str | None = None,
    data_id: str | None,
    webhook_secret: str | None,
) -> bool:
    """Valida header x-signature do Mercado Pago seguindo o manifest oficial HMAC-SHA256."""
    secret = (webhook_secret or "").strip()
    if not secret:
        return True
    if not x_signature or not data_id:
        return False

    ts_val = ""
    v1_val = ""
    for part in x_signature.split(","):
        piece = part.strip()
        if piece.startswith("ts="):
            ts_val = piece[3:].strip()
        elif piece.startswith("v1="):
            v1_val = piece[3:].strip()
    if not ts_val or not v1_val:
        return False

    # Mercado Pago usa template oficial `id:[data.id];request-id:[x-request-id];ts:[ts];`
    # ou variante legada `id:[data.id];request-timestamp:[ts];`. Aceitamos ambos com hmac.compare_digest.
    clean_id = str(data_id).lower()
    manifests: list[str] = []
    if x_request_id and x_request_id.strip():
        manifests.append(f"id:{clean_id};request-id:{x_request_id.strip()};ts:{ts_val};")
    manifests.append(f"id:{clean_id};request-timestamp:{ts_val};")

    for manifest in manifests:
        expected = hmac.new(
            secret.encode("utf-8"),
            manifest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected.lower(), v1_val.lower()):
            return True
    return False


def _resolve_effective_webhook_secret(db: Session, settings: Settings) -> str | None:
    conn = get_active_mp_connection(db)
    if conn is not None and conn.webhook_secret_enc:
        dec = decrypt_secret(conn.webhook_secret_enc, settings)
        if dec:
            return dec
    if settings.mercadopago_webhook_secret is not None:
        return settings.mercadopago_webhook_secret.get_secret_value().strip() or None
    return None


def _restore_order_inventory_on_cancel(db: Session, order: Order) -> None:
    """Devolve unidades ao estoque atomicamente quando pagamento online falha ou cancela."""
    for item in order.items:
        db.execute(
            update(Inventory)
            .where(Inventory.product_id == item.product_id)
            .values(quantity_available=Inventory.quantity_available + int(item.quantity))
        )


def reconcile_mercadopago_payment(
    db: Session,
    settings: Settings,
    *,
    data_id: str | None = None,
    external_reference: str | None = None,
    event_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
    local_simulation_status: str | None = None,
    local_payment_method: str | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    mp_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Reconcilia status de pagamento do Mercado Pago de forma transacional e idempotente."""
    dedup_key = (event_id or "").strip()
    if dedup_key:
        raw_hash = hashlib.sha256(
            json.dumps(raw_payload or {}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        already = db.scalar(
            select(WebhookProcessedEvent).where(
                WebhookProcessedEvent.provider == "mercadopago",
                WebhookProcessedEvent.event_id == dedup_key,
            )
        )
        if already is not None:
            return {"status": "duplicate_ignored", "event_id": dedup_key}
        try:
            db.add(
                WebhookProcessedEvent(
                    provider="mercadopago",
                    event_id=dedup_key,
                    payload_hash=raw_hash,
                )
            )
            db.flush()
        except IntegrityError:
            db.rollback()
            return {"status": "duplicate_ignored", "event_id": dedup_key}

    conn = get_active_mp_connection(db)
    mp_status = (local_simulation_status or "").strip().lower()
    mp_detail = "sandbox_simulated" if mp_status else ""
    mp_method = (local_payment_method or "").strip() or None
    resolved_ref = (external_reference or "").strip().upper() or None
    resolved_payment_id = (str(data_id).strip() if data_id else "") or None

    if mp_status:
        if conn is None or conn.connection_mode != "local_sandbox" or settings.app_env == "production":
            raise AuthorizationError(
                "Ação de simulação local permitida apenas quando conectado em Modo Sandbox Local."
            )
    elif resolved_payment_id and conn is not None and conn.connection_mode != "local_sandbox":
        token = _get_valid_access_token(db, settings, conn, transport=mp_transport)
        if not token:
            raise ConfigurationError("Token Mercado Pago ausente para consultar pagamento.")
        try:
            with httpx.Client(timeout=15.0, transport=mp_transport) as client:
                pay_resp = client.get(
                    f"{_MP_API_BASE}/v1/payments/{resolved_payment_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                if pay_resp.status_code >= 400:
                    raise ExternalServiceError(
                        f"Falha ao consultar pagamento {resolved_payment_id} no Mercado Pago.",
                        details={"status_code": pay_resp.status_code},
                    )
                pay_data = pay_resp.json()
        except ExternalServiceError:
            raise
        except Exception as exc:
            raise ExternalServiceError(f"Erro ao consultar Mercado Pago /v1/payments: {exc}") from exc

        mp_status = str(pay_data.get("status") or "pending").strip().lower()
        mp_detail = str(pay_data.get("status_detail") or "").strip()[:120]
        mp_method = str(pay_data.get("payment_method_id") or "").strip() or None
        ext = str(pay_data.get("external_reference") or "").strip().upper()
        if ext:
            resolved_ref = ext
        raw_paid_amount = pay_data.get("transaction_amount")
        raw_currency = str(pay_data.get("currency_id") or "BRL").strip().upper()
    else:
        db.commit()
        return {"status": "ignored_no_payment_context"}

    if mp_status not in {"approved", "rejected", "cancelled", "refunded", "in_process", "pending"}:
        mp_status = "pending"

    tx: PaymentTransaction | None = None
    if resolved_ref:
        tx = db.scalar(
            select(PaymentTransaction)
            .where(PaymentTransaction.external_reference == resolved_ref)
            .with_for_update()
        )
    if tx is None and resolved_payment_id:
        tx = db.scalar(
            select(PaymentTransaction)
            .where(PaymentTransaction.provider_payment_id == resolved_payment_id)
            .with_for_update()
        )
    if tx is None:
        db.commit()
        return {"status": "ignored_order_not_found", "external_reference": resolved_ref}

    order = (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.id == tx.order_id)
            .with_for_update()
        )
        .unique()
        .first()
    )
    if order is None:
        db.commit()
        return {"status": "ignored_order_missing", "external_reference": resolved_ref}

    # Integridade financeira: valida valor pago e moeda BRL antes de aprovar pedido real
    if mp_status == "approved" and not local_simulation_status:
        if raw_currency != "BRL":
            raise DomainValidationError(
                "Moeda retornada pelo provedor de pagamento diverge de BRL.",
                details={"currency_id": raw_currency, "order_number": order.order_number},
            )
        if raw_paid_amount is not None:
            paid_dec = Decimal(str(raw_paid_amount)).quantize(Decimal("0.01"))
            expected_dec = Decimal(order.total_amount).quantize(Decimal("0.01"))
            if paid_dec + Decimal("0.01") < expected_dec:
                raise DomainValidationError(
                    "Valor confirmado pelo Mercado Pago é inferior ao total do pedido.",
                    details={
                        "paid_amount": str(paid_dec),
                        "expected_amount": str(expected_dec),
                        "order_number": order.order_number,
                    },
                )

    prev_tx_status = tx.status
    prev_order_status = order.status

    # Impede regressao tardia de pagamento ja aprovado para rejected/cancelled (apenas refunded permitido)
    if prev_tx_status == "approved" and mp_status in {"pending", "in_process", "rejected", "cancelled"}:
        db.commit()
        return {
            "status": "ignored_already_approved",
            "order_number": order.order_number,
            "order_status": order.status,
            "payment_status": order.payment_status,
        }

    tx.status = mp_status
    if mp_detail:
        tx.status_detail = mp_detail
    if resolved_payment_id:
        tx.provider_payment_id = resolved_payment_id
    elif mp_status and not tx.provider_payment_id:
        tx.provider_payment_id = f"SBX-PAY-{secrets.token_hex(5).upper()}"
    if mp_method:
        tx.payment_method = mp_method[:48]

    should_notify_approved = False
    if mp_status == "approved":
        order.payment_status = "paid"
        if order.status == "pending":
            order.status = "confirmed"
        should_notify_approved = prev_tx_status != "approved"
    elif mp_status in {"rejected", "cancelled"}:
        order.payment_status = "failed"
        if prev_order_status != "cancelled":
            order.status = "cancelled"
            _restore_order_inventory_on_cancel(db, order)
    elif mp_status == "refunded":
        order.payment_status = "refunded"
        if prev_order_status != "cancelled":
            order.status = "cancelled"
            _restore_order_inventory_on_cancel(db, order)
    else:
        order.payment_status = "pending"

    from app.database.models import Reservation

    linked_reservations = db.scalars(
        select(Reservation).where(Reservation.order_id == order.id)
    ).all()
    for resv in linked_reservations:
        if mp_status == "approved":
            resv.status = "completed"
        elif mp_status in {"rejected", "cancelled", "refunded"}:
            resv.status = "cancelled"

    record_audit_log(
        db,
        action=f"mercadopago.payment_{mp_status}",
        entity_type="payment_transaction",
        entity_id=tx.id,
        after_data={
            "order_number": order.order_number,
            "payment_status": order.payment_status,
            "order_status": order.status,
            "provider_payment_id": tx.provider_payment_id,
            "environment": tx.environment,
        },
    )
    db.commit()

    staff_notif: dict[str, Any] | None = None
    if should_notify_approved:
        cust = db.get(Customer, order.customer_id) if order.customer_id else None
        msg = build_checkout_pickup_message(
            order_number=order.order_number,
            customer_name=(cust.name if cust and cust.name else order.shipping_address),
            customer_phone=(cust.phone if cust else None),
            payment_label=f"Mercado Pago ({tx.environment.upper()} · {tx.payment_method})",
            items_lines=[
                f"{it.quantity}x {it.product_name} ({it.product_sku}) - R$ {Decimal(it.line_total):.2f}"
                for it in order.items
            ],
            total_amount_str=f"{Decimal(order.total_amount):.2f}",
            fulfillment_label="Pagamento Online Mercado Pago",
            notes=order.notes,
        )
        staff_notif = dispatch_staff_notification(
            department="vendas",
            event_type="sales_reservation",
            message=msg,
            reference_code=order.order_number,
            db=db,
            settings=settings,
            wuzapi_transport=wuzapi_transport,
            commit=True,
        )
        is_from_reservation = bool(linked_reservations) or (order.notes or "").startswith(
            "Origem: Reserva "
        )
        is_pickup_order = (
            (order.payment_method or "").startswith("pickup_")
            or (order.shipping_address or "").strip().lower().startswith("retirada")
            or "retirada na loja" in (order.notes or "").lower()
        )
        if not is_from_reservation and not is_pickup_order and order.cart_id is not None:
            store_snap = get_store_settings_snapshot(db, settings=settings)
            courier_msg = build_courier_delivery_message(
                store_name=str(store_snap.get("store_name") or "ALPHATRIX"),
                order_number=order.order_number,
                items=[(it.product_name, int(it.quantity)) for it in order.items],
                pickup_address=str(store_snap.get("address") or "Consulte o endereço da loja"),
                delivery_address=order.shipping_address,
            )
            courier_notif = dispatch_staff_notification(
                department="entregadores",
                event_type="courier",
                message=courier_msg,
                reference_code=order.order_number,
                db=db,
                settings=settings,
                wuzapi_transport=wuzapi_transport,
                commit=True,
            )
            staff_notif["courier_notification"] = courier_notif

    return {
        "status": "processed",
        "order_number": order.order_number,
        "payment_status": order.payment_status,
        "order_status": order.status,
        "transaction_status": tx.status,
        "provider_payment_id": tx.provider_payment_id,
        "environment": tx.environment,
        "staff_notification": staff_notif,
    }


def resolve_webhook_secret(db: Session, settings: Settings) -> str | None:
    return _resolve_effective_webhook_secret(db, settings)
