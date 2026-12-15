"""Rotas administrativas de integracao com Google Calendar OAuth2, Wuzapi WhatsApp e destinatarios."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Delivery, User
from app.database.session import get_db
from app.exceptions import ResourceNotFoundError
from app.routes.deps import get_app_settings, require_admin
from app.services import operations_service
from app.services.google_calendar_service import (
    build_google_authorize_url,
    complete_google_oauth_callback,
    create_or_update_delivery_event,
    disconnect_google_calendar,
    get_google_connection_status,
    sync_deliveries_from_google,
)
from app.services.staff_notifications import autofill_connected_recipients
from app.services.wuzapi_service import (
    EVENT_LABELS,
    add_recipient,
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
    instance_name: str = Field(default="akitem-loja", min_length=2, max_length=64)


class WuzapiTestMessageRequest(BaseModel):
    phone: str = Field(..., min_length=8, max_length=32)
    message: str = Field(
        default="Teste de integração WhatsApp Wuzapi — AKITEM AI Commerce conectado.",
        min_length=3,
        max_length=1000,
    )


class RecipientCreateRequest(BaseModel):
    event_type: str = Field(..., min_length=3, max_length=48)
    recipient_name: str = Field(..., min_length=2, max_length=120)
    whatsapp_phone: str = Field(..., min_length=8, max_length=32)


class DeliveryCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


def _google_transport(request: Request) -> Any:
    return getattr(request.app.state, "google_http_transport", None)


def _wuzapi_transport(request: Request) -> Any:
    return getattr(request.app.state, "wuzapi_http_transport", None)


@router.get(
    "/status",
    summary="Inspect Google Calendar OAuth, Wuzapi WhatsApp, and routing status (Admin only)",
)
def get_integrations_status(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    _client, cfg = build_wuzapi_client_from_db(db, settings)
    return {
        "google_calendar": get_google_connection_status(db, settings),
        "wuzapi": serialize_wuzapi_status(cfg, settings),
        "recipients": list_recipients(db),
        "event_types": [
            {"event_type": key, "label": label} for key, label in EVENT_LABELS.items()
        ],
        "dispatch_logs": list_dispatch_logs(db, limit=30),
    }


@router.get(
    "/google/authorize",
    summary="Generate Google OAuth2 authorization URL for Calendar scheduling (Admin only)",
)
def google_authorize(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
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


@router.get(
    "/google/callback",
    name="google_oauth_callback",
    summary="Complete Google OAuth2 authorization and store encrypted Calendar tokens (Admin only)",
)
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
        if wants_html:
            return RedirectResponse(
                url=f"/admin?tab=integrations&google_error={error}",
                status_code=status.HTTP_302_FOUND,
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Google OAuth error: {error}")

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing OAuth code or state parameter",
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


@router.post(
    "/google/disconnect",
    summary="Disconnect stored Google Calendar OAuth account (Admin only)",
)
def google_disconnect(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return disconnect_google_calendar(db)


@router.post(
    "/google/sync",
    summary="Pull post-booking updates and cancellations from connected Google Calendar (Admin only)",
)
def google_sync_deliveries(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, int]:
    return sync_deliveries_from_google(
        db,
        settings,
        transport=_google_transport(request),
    )


@router.post(
    "/deliveries/{delivery_id}/sync-google",
    summary="Push a specific scheduled delivery to Google Calendar (Admin only)",
)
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
            f"Delivery {delivery_id} not found", details={"delivery_id": delivery_id}
        )
    return create_or_update_delivery_event(
        db,
        settings,
        delivery,
        transport=_google_transport(request),
    )


@router.post(
    "/deliveries/{delivery_id}/cancel",
    summary="Cancel a scheduled delivery locally, on Google Calendar, and notify manager (Admin only)",
)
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


@router.put(
    "/wuzapi/config",
    summary="Save Wuzapi server URL, user token, and webhook secret (Admin only)",
)
def configure_wuzapi(
    payload: WuzapiConfigRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    cfg = save_wuzapi_config(
        db,
        settings,
        base_url=payload.base_url,
        user_token=payload.user_token,
        webhook_secret=payload.webhook_secret,
    )
    return serialize_wuzapi_status(cfg, settings)


@router.post(
    "/wuzapi/provision",
    summary="One-click Wuzapi user provisioning, webhook registration, and QR generation (Admin only)",
)
def wuzapi_one_click_provision(
    payload: WuzapiProvisionRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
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


@router.post(
    "/wuzapi/connect",
    summary="Start Wuzapi WhatsApp session, register webhook, and retrieve pairing QR code (Admin only)",
)
def wuzapi_connect(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return connect_and_fetch_qr(
        db,
        settings,
        webhook_base_url=str(request.base_url).rstrip("/"),
        transport=_wuzapi_transport(request),
    )


@router.get(
    "/wuzapi/status",
    summary="Refresh Wuzapi WhatsApp connection and QR status (Admin only)",
)
def wuzapi_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return refresh_wuzapi_session_status(
        db,
        settings,
        transport=_wuzapi_transport(request),
    )


@router.post(
    "/wuzapi/disconnect",
    summary="Disconnect Wuzapi WhatsApp session (Admin only)",
)
def wuzapi_disconnect(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return disconnect_wuzapi_session(
        db,
        settings,
        transport=_wuzapi_transport(request),
    )


@router.post(
    "/wuzapi/test",
    summary="Send a test WhatsApp message via Wuzapi (Admin only)",
)
def wuzapi_test_send(
    payload: WuzapiTestMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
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


@router.get(
    "/recipients",
    summary="List WhatsApp recipients configured per agent event (Admin only)",
)
def get_notification_recipients(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return {
        "items": list_recipients(db),
        "event_types": [
            {"event_type": key, "label": label} for key, label in EVENT_LABELS.items()
        ],
    }


@router.post(
    "/recipients",
    status_code=status.HTTP_201_CREATED,
    summary="Add or update a WhatsApp recipient for an operational agent event (Admin only)",
)
def create_notification_recipient(
    payload: RecipientCreateRequest,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return add_recipient(
        db,
        event_type=payload.event_type,
        recipient_name=payload.recipient_name,
        whatsapp_phone=payload.whatsapp_phone,
    )


@router.post(
    "/recipients/auto-fill-connected",
    summary="Configure paired Wuzapi WhatsApp number for unconfigured agent event types (Admin only)",
)
def autofill_recipients_from_connected_wuzapi(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return autofill_connected_recipients(db, settings)


@router.patch(
    "/recipients/{recipient_id}/toggle",
    summary="Enable or disable a WhatsApp recipient (Admin only)",
)
def toggle_notification_recipient(
    recipient_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return toggle_recipient(db, recipient_id)


@router.delete(
    "/recipients/{recipient_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a WhatsApp recipient (Admin only)",
)
def remove_notification_recipient(
    recipient_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> None:
    delete_recipient(db, recipient_id)


@router.get(
    "/dispatch-logs",
    summary="List recent WhatsApp notification dispatches (Admin only)",
)
def get_dispatch_logs(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return {"items": list_dispatch_logs(db, limit=limit)}
