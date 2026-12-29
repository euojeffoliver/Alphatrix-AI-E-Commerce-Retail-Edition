"""Rotas administrativas de integracao com Google Calendar OAuth2, Wuzapi WhatsApp e destinatarios."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import Delivery, User
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.deps import (
    audit_context,
    require_fresh_second_factor,
    current_session_jti,
    MERCADOPAGO_2FA_COOKIE_NAME,
    extract_mercadopago_stepup_token,
    get_app_settings,
    is_mercadopago_stepup_unlocked,
    require_admin,
    require_mercadopago_stepup_2fa,
    require_settings_admin,
)
from app.schemas.whatsapp import ConversationOptions
from app.services import (
    mercadopago_account,
    mercadopago_connection,
    mercadopago_service,
    operations_service,
    store_config_service,
)
from app.services.analytics_service import period_start
from app.services.security import compute_auth_version, create_stepup_token, revoke_session_token
from app.services.google_calendar_service import (
    build_google_authorize_url,
    complete_google_oauth_callback,
    create_or_update_delivery_event,
    disconnect_google_calendar,
    get_google_connection_status,
    sync_deliveries_from_google,
)
from app.services.staff_notifications import (
    autofill_connected_recipients,
    SECTOR_TEST,
    dispatch_staff_notification,
    retry_pending_notifications,
)
from app.services.whatsapp_conversation import (
    conversation_options,
    save_conversation_options,
)
from app.services.wuzapi_service import (
    EVENT_LABELS,
    add_recipient,
    ai_replies_enabled,
    build_wuzapi_client_from_db,
    connect_and_fetch_qr,
    delete_recipient,
    disconnect_wuzapi_session,
    list_dispatch_logs,
    list_recipients,
    provision_wuzapi_instance,
    refresh_wuzapi_session_status,
    save_wuzapi_config,
    serialize_wuzapi_status,
    toggle_recipient,
)

router = APIRouter(
    prefix="/api/v1/admin/integrations",
    tags=["Admin Integrations (Google Calendar & Wuzapi)"],
)


class WuzapiConfigRequest(BaseModel):
    base_url: str = Field(..., min_length=8, max_length=255)
    user_token: str | None = Field(default=None, max_length=255)
    webhook_secret: str | None = Field(default=None, max_length=255)


class WuzapiProvisionRequest(BaseModel):
    base_url: str | None = Field(default=None, max_length=255)
    admin_token: str | None = Field(default=None, max_length=255)
    user_token: str | None = Field(default=None, max_length=255)
    webhook_secret: str | None = Field(default=None, max_length=255)
    instance_name: str = Field(default="alphatrix-loja", min_length=2, max_length=64)


class WuzapiTestMessageRequest(BaseModel):
    phone: str = Field(..., min_length=8, max_length=32)
    message: str = Field(
        default="Teste de integração do WhatsApp: conectado.",
        min_length=3,
        max_length=1000,
    )


class RecipientCreateRequest(BaseModel):
    event_type: str = Field(..., min_length=3, max_length=48)
    recipient_name: str = Field(..., min_length=2, max_length=120)
    whatsapp_phone: str = Field(..., min_length=8, max_length=32)


class RecipientTestRequest(BaseModel):
    event_type: str | None = Field(default=None, max_length=48)


class DeliveryCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class MercadoPagoUnlock2FARequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)


class MercadoPagoSandboxConnectRequest(BaseModel):
    collector_email: str | None = Field(default=None, max_length=255)
    store_label: str | None = Field(default=None, max_length=120)


class MercadoPagoTokenConnectRequest(BaseModel):
    access_token: str = Field(..., min_length=10, max_length=300)
    public_key: str | None = Field(default=None, max_length=255)
    webhook_secret: str | None = Field(default=None, max_length=255)
    sandbox_enabled: bool = False
    code: str = Field(..., min_length=6, max_length=32)


class MercadoPagoSettingsUpdateRequest(BaseModel):
    sandbox_enabled: bool | None = None
    checkout_enabled: bool | None = None
    public_key: str | None = Field(default=None, max_length=255)
    webhook_secret: str | None = Field(default=None, max_length=255)
    code: str | None = Field(default=None, min_length=6, max_length=32)


def _google_transport(request: Request) -> Any:
    return getattr(request.app.state, "google_http_transport", None)


def _mp_transport(request: Request) -> Any:
    return getattr(request.app.state, "mercadopago_http_transport", None)


def _wuzapi_transport(request: Request) -> Any:
    return getattr(request.app.state, "wuzapi_http_transport", None)


@router.get("/status")
def get_integrations_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    _client, cfg = build_wuzapi_client_from_db(db, settings)
    mp_unlocked, mp_exp = is_mercadopago_stepup_unlocked(
        request, current_user=admin_user, settings=settings, db=db
    )
    mp_status = mercadopago_connection.get_mercadopago_status(db, settings)
    if not mp_unlocked:
        # Mantem Public Key completa oculta ate a verificacao 2FA do modulo
        mp_status["public_key"] = None
    mp_status["stepup_2fa_unlocked"] = mp_unlocked
    mp_status["stepup_2fa_ttl_seconds"] = (
        max(0, int(mp_exp - time.time())) if (mp_unlocked and mp_exp) else 0
    )
    return {
        "ai_image_generation_enabled": store_config_service.is_ai_image_generation_enabled(db),
        "google_calendar": get_google_connection_status(db, settings),
        "mercadopago": mp_status,
        "wuzapi": {
            **serialize_wuzapi_status(cfg, settings),
            "ai_replies": ai_replies_enabled(db),
            "conversation": conversation_options(db),
        },
        "recipients": list_recipients(db),
        "event_types": [
            {"event_type": key, "label": label} for key, label in EVENT_LABELS.items()
        ],
        "dispatch_logs": list_dispatch_logs(db, limit=30),
    }


@router.get("/mercadopago/2fa/status")
def mercadopago_2fa_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    unlocked, exp = is_mercadopago_stepup_unlocked(
        request, current_user=admin_user, settings=settings, db=db
    )
    return {
        "unlocked": unlocked,
        "expires_at": exp,
        "ttl_remaining_seconds": max(0, int(exp - time.time())) if (unlocked and exp) else 0,
    }


@router.post("/mercadopago/2fa/unlock")
def mercadopago_unlock_with_2fa(
    payload: MercadoPagoUnlock2FARequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    require_fresh_second_factor(request, db, settings, admin_user, payload.code)

    ttl_seconds = 600
    token = create_stepup_token(
        user_id=admin_user.id,
        purpose="mercadopago_manage",
        auth_version=compute_auth_version(admin_user),
        settings=settings,
        ttl_seconds=ttl_seconds,
        session_jti=current_session_jti(request),
    )
    response.set_cookie(
        key=MERCADOPAGO_2FA_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )
    record_audit_log(
        db,
        action="mercadopago.2fa_unlocked",
        entity_type="user",
        entity_id=admin_user.id,
        actor_user=admin_user,
        **audit_context(request),
        commit=True,
    )
    return {
        "unlocked": True,
        "expires_in_seconds": ttl_seconds,
    }


@router.post("/mercadopago/2fa/lock")
def mercadopago_lock_2fa(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, bool]:
    stepup_tok = extract_mercadopago_stepup_token(request)
    if stepup_tok:
        revoke_session_token(stepup_tok, settings, db=db, allow_challenge=True)
    response.delete_cookie(key=MERCADOPAGO_2FA_COOKIE_NAME, path="/")
    record_audit_log(
        db,
        action="mercadopago.2fa_locked",
        entity_type="user",
        entity_id=admin_user.id,
        actor_user=admin_user,
        **audit_context(request),
        commit=True,
    )
    return {"unlocked": False}


@router.get("/mercadopago/authorize")
def mercadopago_authorize(
    request: Request,
    return_to: str = Query(default="/admin"),
    sandbox: bool = Query(default=True),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_mercadopago_stepup_2fa),
) -> dict[str, str]:
    redirect_uri = mercadopago_connection.resolve_oauth_redirect_uri(
        settings, fallback=str(request.url_for("mercadopago_oauth_callback"))
    )
    authorize_url = mercadopago_connection.build_mercadopago_authorize_url(
        db,
        settings,
        user_id=admin_user.id,
        session_jti=current_session_jti(request),
        redirect_uri=redirect_uri,
        return_to=return_to,
        sandbox=sandbox,
    )
    record_audit_log(
        db,
        action="mercadopago.oauth_started",
        entity_type="user",
        entity_id=admin_user.id,
        actor_user=admin_user,
        **audit_context(request),
        commit=True,
    )
    return {"authorize_url": authorize_url, "redirect_uri": redirect_uri}


@router.get("/mercadopago/callback", name="mercadopago_oauth_callback")
def mercadopago_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
):
    wants_html = "text/html" in (request.headers.get("accept") or "").lower()
    if error:
        safe_err = quote(str(error).strip()[:80], safe="")
        if wants_html:
            return RedirectResponse(
                url=f"/admin?tab=integrations&mp_error={safe_err}",
                status_code=status.HTTP_302_FOUND,
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"O Mercado Pago recusou a autorização: {error}")

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A autorização voltou incompleta. Tente conectar de novo.",
        )

    result = mercadopago_connection.complete_mercadopago_oauth_callback(
        db,
        settings,
        code=code,
        state=state,
        admin_user=admin_user,
        session_jti=current_session_jti(request),
        audit_ctx=audit_context(request),
        transport=_mp_transport(request),
    )
    if wants_html:
        dest = result.get("return_to") or "/admin"
        sep = "&" if "?" in dest else "?"
        outcome = "pending" if result.get("pending_change") else "connected"
        suffix = f"{sep}tab=integrations&mp={outcome}" if dest == "/admin" else f"{sep}mp={outcome}"
        return RedirectResponse(url=f"{dest}{suffix}", status_code=status.HTTP_302_FOUND)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result)


@router.post("/mercadopago/connect-sandbox")
def mercadopago_connect_local_sandbox(
    request: Request,
    payload: MercadoPagoSandboxConnectRequest | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_mercadopago_stepup_2fa),
) -> dict[str, Any]:
    body = payload or MercadoPagoSandboxConnectRequest()
    return mercadopago_connection.connect_mercadopago_local_sandbox(
        db,
        settings,
        collector_email=body.collector_email,
        store_label=body.store_label,
        audit_ctx=audit_context(request),
        admin_user=admin_user,
    )


@router.post("/mercadopago/connect-token")
def mercadopago_connect_token(
    payload: MercadoPagoTokenConnectRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_mercadopago_stepup_2fa),
) -> dict[str, Any]:
    # A tela ja esta liberada, mas salvar credencial define quem recebe: pede um codigo novo
    require_fresh_second_factor(request, db, settings, admin_user, payload.code)
    return mercadopago_connection.connect_mercadopago_token(
        db,
        settings,
        access_token=payload.access_token,
        public_key=payload.public_key,
        webhook_secret=payload.webhook_secret,
        sandbox_enabled=payload.sandbox_enabled,
        audit_ctx=audit_context(request),
        admin_user=admin_user,
        transport=_mp_transport(request),
    )


@router.put("/mercadopago/settings")
def mercadopago_update_settings(
    payload: MercadoPagoSettingsUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_mercadopago_stepup_2fa),
) -> dict[str, Any]:
    conn = mercadopago_service.get_active_mp_connection(db)
    goes_live = payload.sandbox_enabled is False and conn is not None and conn.sandbox_enabled
    if payload.public_key or payload.webhook_secret or goes_live:
        if not payload.code:
            raise DomainValidationError(
                "Digite o código do autenticador para salvar credenciais ou ligar a cobrança real."
            )
        require_fresh_second_factor(request, db, settings, admin_user, payload.code)
    return mercadopago_connection.update_mercadopago_settings(
        db,
        settings,
        sandbox_enabled=payload.sandbox_enabled,
        checkout_enabled=payload.checkout_enabled,
        public_key=payload.public_key,
        webhook_secret=payload.webhook_secret,
        audit_ctx=audit_context(request),
        admin_user=admin_user,
    )


@router.post("/mercadopago/disconnect")
def mercadopago_disconnect(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_mercadopago_stepup_2fa),
) -> dict[str, Any]:
    return mercadopago_connection.disconnect_mercadopago(
        db,
        settings,
        audit_ctx=audit_context(request),
        admin_user=admin_user,
    )


@router.post("/mercadopago/account-change/cancel")
def mercadopago_cancel_account_change(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    mercadopago_account.cancel_account_change(
        db,
        settings,
        mercadopago_account.get_pending_change(db),
        admin_user=admin_user,
        reason=f"cancelada no Admin por {admin_user.email}",
        audit_ctx=audit_context(request),
    )
    return mercadopago_connection.get_mercadopago_status(db, settings)


@router.get("/mercadopago/transactions")
def mercadopago_transactions(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return {"items": mercadopago_service.list_payment_transactions(db, limit=limit)}


@router.get("/payments/summary")
def payments_summary(
    period: str = Query(default="7d", pattern="^(today|7d|30d|all)$"),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return mercadopago_service.payment_summary(db, since=period_start(period))


@router.get("/google/authorize")
def google_authorize(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_settings_admin),
) -> dict[str, str]:
    redirect_uri = settings.google_oauth_redirect_uri or str(
        request.url_for("google_oauth_callback")
    )
    authorize_url, _state = build_google_authorize_url(
        user_id=admin_user.id,
        settings=settings,
        redirect_uri=redirect_uri,
    )
    return {"authorize_url": authorize_url, "redirect_uri": redirect_uri}


@router.get("/google/callback", name="google_oauth_callback")
def google_oauth_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
):
    wants_html = "text/html" in (request.headers.get("accept") or "").lower()
    if error:
        safe_err = quote(str(error).strip()[:80], safe="")
        if wants_html:
            return RedirectResponse(
                url=f"/admin?tab=integrations&google_error={safe_err}",
                status_code=status.HTTP_302_FOUND,
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"O Google recusou a autorização: {error}")

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A autorização voltou incompleta. Tente conectar de novo.",
        )

    redirect_uri = settings.google_oauth_redirect_uri or str(
        request.url_for("google_oauth_callback")
    )
    result = complete_google_oauth_callback(
        db,
        settings,
        code=code,
        state=state,
        admin_user=admin_user,
        redirect_uri=redirect_uri,
        transport=_google_transport(request),
    )
    if wants_html:
        return RedirectResponse(
            url="/admin?tab=integrations&google=connected",
            status_code=status.HTTP_302_FOUND,
        )
    return JSONResponse(status_code=status.HTTP_200_OK, content=result)


@router.post("/google/disconnect")
def google_disconnect(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return disconnect_google_calendar(db)


@router.post("/google/sync")
def google_sync_deliveries(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, int]:
    return sync_deliveries_from_google(
        db,
        settings,
        transport=_google_transport(request),
    )


@router.post("/deliveries/{delivery_id}/sync-google")
def push_delivery_to_google(
    delivery_id: int,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise ResourceNotFoundError(
            "Entrega não encontrada.", details={"delivery_id": delivery_id}
        )
    return create_or_update_delivery_event(
        db,
        settings,
        delivery,
        transport=_google_transport(request),
    )


@router.post("/deliveries/{delivery_id}/cancel")
def cancel_scheduled_delivery(
    delivery_id: int,
    payload: DeliveryCancelRequest,
    request: Request,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return operations_service.cancel_delivery_logic(
        db,
        delivery_id=delivery_id,
        reason=payload.reason,
        google_transport=_google_transport(request),
        wuzapi_transport=_wuzapi_transport(request),
    )


@router.put("/wuzapi/config")
def configure_wuzapi(
    payload: WuzapiConfigRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    cfg = save_wuzapi_config(
        db,
        settings,
        base_url=payload.base_url,
        user_token=payload.user_token,
        webhook_secret=payload.webhook_secret,
    )
    return serialize_wuzapi_status(cfg, settings)


@router.post("/wuzapi/provision")
def wuzapi_one_click_provision(
    payload: WuzapiProvisionRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return provision_wuzapi_instance(
        db,
        settings,
        base_url=payload.base_url,
        admin_token=payload.admin_token,
        user_token=payload.user_token,
        webhook_secret=payload.webhook_secret,
        webhook_base_url=str(request.base_url).rstrip("/"),
        instance_name=payload.instance_name,
        transport=_wuzapi_transport(request),
    )


@router.post("/wuzapi/connect")
def wuzapi_connect(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return connect_and_fetch_qr(
        db,
        settings,
        webhook_base_url=str(request.base_url).rstrip("/"),
        transport=_wuzapi_transport(request),
    )


@router.get("/wuzapi/status")
def wuzapi_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return refresh_wuzapi_session_status(
        db,
        settings,
        transport=_wuzapi_transport(request),
    )


@router.post("/wuzapi/disconnect")
def wuzapi_disconnect(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return disconnect_wuzapi_session(
        db,
        settings,
        transport=_wuzapi_transport(request),
    )


class WuzapiConversationRequest(ConversationOptions):
    enabled: bool


@router.put("/wuzapi/conversation")
def wuzapi_conversation(
    payload: WuzapiConversationRequest,
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    save_conversation_options(
        db, enabled=payload.enabled, options=payload.model_dump(exclude={"enabled"}), actor=admin_user
    )
    return payload.model_dump()


@router.post("/wuzapi/test")
def wuzapi_test_send(
    payload: WuzapiTestMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    client, _cfg = build_wuzapi_client_from_db(
        db,
        settings,
        transport=_wuzapi_transport(request),
    )
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Configure a URL e o User Token do Wuzapi antes de testar o envio.",
        )
    api_res = client.send_text_message(phone=payload.phone, body=payload.message)
    return {"sent": True, "phone": payload.phone, "provider_response": api_res}


@router.get("/recipients")
def get_notification_recipients(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return {
        "items": list_recipients(db),
        "event_types": [
            {"event_type": key, "label": label} for key, label in EVENT_LABELS.items()
        ],
    }


@router.post("/recipients", status_code=status.HTTP_201_CREATED)
def create_notification_recipient(
    payload: RecipientCreateRequest,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return add_recipient(
        db,
        event_type=payload.event_type,
        recipient_name=payload.recipient_name,
        whatsapp_phone=payload.whatsapp_phone,
    )


@router.post("/recipients/auto-fill-connected")
def autofill_recipients_from_connected_wuzapi(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return autofill_connected_recipients(db, settings)


@router.patch("/recipients/{recipient_id}/toggle")
def toggle_notification_recipient(
    recipient_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return toggle_recipient(db, recipient_id)


@router.delete("/recipients/{recipient_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_notification_recipient(
    recipient_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> None:
    delete_recipient(db, recipient_id)


@router.get("/dispatch-logs")
def get_dispatch_logs(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return {"items": list_dispatch_logs(db, limit=limit)}


@router.post("/recipients/test")
def test_sector_notifications(
    payload: RecipientTestRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    target_events = (
        [payload.event_type.strip().lower()]
        if payload.event_type and payload.event_type.strip()
        else [k for k in EVENT_LABELS.keys() if k != "courier"]
    )
    results: list[dict[str, Any]] = []
    total_sent = 0
    total_queued = 0
    for ev in target_events:
        if ev not in EVENT_LABELS:
            raise DomainValidationError(f"Setor inválido: '{ev}'")
        label = EVENT_LABELS[ev]
        res = dispatch_staff_notification(
            department=ev,
            event_type=ev,
            message=(
                f"TESTE DE SETOR ({label})\n"
                "Canal conectado via WhatsApp da loja pronto para receber alertas operacionais."
            ),
            reference_code=SECTOR_TEST,
            db=db,
            settings=settings,
            wuzapi_transport=_wuzapi_transport(request),
            commit=True,
        )
        total_sent += int(res.get("wuzapi_sent_count") or 0)
        total_queued += sum(d["status"] == "queued" for d in res.get("deliveries") or [])
        results.append(
            {
                "event_type": ev,
                "label": label,
                "wuzapi_sent_count": int(res.get("wuzapi_sent_count") or 0),
                "deliveries": res.get("deliveries") or [],
            }
        )
    return {
        "total_sent": total_sent,
        "total_queued": total_queued,
        "results": results,
    }


@router.post("/dispatch-logs/retry")
def retry_dispatch_logs_now(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return retry_pending_notifications(
        db,
        settings=settings,
        wuzapi_transport=_wuzapi_transport(request),
        ignore_backoff=True,
    )
