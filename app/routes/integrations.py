"""Rotas administrativas de integracao com Google Calendar OAuth2, Wuzapi WhatsApp e destinatarios."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.ai.image_generation import resolve_candidate_image_models
from app.core.audit import record_audit_log
from app.database.models import Delivery, StoreSettings, User
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.deps import get_app_settings, require_admin
from app.services import mercadopago_service, operations_service, store_config_service
from app.services.llm_factory import classify_gemini_error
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
    dispatch_staff_notification,
    retry_pending_notifications,
)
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
    instance_name: str = Field(default="alphatrix-loja", min_length=2, max_length=64)


class WuzapiTestMessageRequest(BaseModel):
    phone: str = Field(..., min_length=8, max_length=32)
    message: str = Field(
        default="Teste de integração WhatsApp Wuzapi — ALPHATRIX AI Commerce conectado.",
        min_length=3,
        max_length=1000,
    )


class GeminiConfigUpdateRequest(BaseModel):
    image_model: str | None = Field(default=None, min_length=3, max_length=80)
    ai_image_generation_enabled: bool | None = None


class RecipientCreateRequest(BaseModel):
    event_type: str = Field(..., min_length=3, max_length=48)
    recipient_name: str = Field(..., min_length=2, max_length=120)
    whatsapp_phone: str = Field(..., min_length=8, max_length=32)


class RecipientTestRequest(BaseModel):
    event_type: str | None = Field(default=None, max_length=48)


class DeliveryCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class MercadoPagoSandboxConnectRequest(BaseModel):
    collector_email: str | None = Field(default=None, max_length=255)
    store_label: str | None = Field(default=None, max_length=120)


class MercadoPagoTokenConnectRequest(BaseModel):
    access_token: str = Field(..., min_length=10, max_length=300)
    public_key: str | None = Field(default=None, max_length=255)
    webhook_secret: str | None = Field(default=None, max_length=255)
    sandbox_enabled: bool = True


class MercadoPagoSettingsUpdateRequest(BaseModel):
    sandbox_enabled: bool | None = None
    checkout_enabled: bool | None = None
    webhook_secret: str | None = Field(default=None, max_length=255)


def _google_transport(request: Request) -> Any:
    return getattr(request.app.state, "google_http_transport", None)


def _mp_transport(request: Request) -> Any:
    return getattr(request.app.state, "mercadopago_http_transport", None)


def _wuzapi_transport(request: Request) -> Any:
    return getattr(request.app.state, "wuzapi_http_transport", None)


def _build_gemini_ai_status(
    settings: Settings,
    *,
    db: Session | None = None,
    check_live: bool = False,
    probe_generation: bool = False,
    probe_image: bool = False,
) -> dict[str, Any]:
    configured = bool(settings.is_gemini_configured and settings.google_api_key)
    ai_image_enabled = store_config_service.is_ai_image_generation_enabled(db)
    effective_image_model = store_config_service.get_effective_gemini_image_model(db, settings=settings)
    candidate_models = resolve_candidate_image_models(effective_image_model)
    info: dict[str, Any] = {
        "configured": configured,
        "llm_model": settings.gemini_llm_model,
        "embedding_model": settings.gemini_embedding_model,
        "ai_image_generation_enabled": ai_image_enabled,
        "image_model": effective_image_model,
        "env_default_image_model": settings.gemini_image_model,
        "candidate_image_models": candidate_models,
        "live_checked": False,
        "llm_working": None,
        "nano_banana_available": False,
        "image_generation_working": None,
        "image_quota_status": "disabled_optional" if not ai_image_enabled else "unknown",
        "working_image_model": None,
        "available_image_models": candidate_models,
        "diagnostic_message": (
            (
                "Gemini ativo para Chat, Visão e Textos. Geração de imagens por IA é opcional e está desligada (recomendado)."
                if not ai_image_enabled
                else "Chave GOOGLE_API_KEY carregada com geração de imagens por IA opcional ativada."
            )
            if configured
            else "GOOGLE_API_KEY não configurada ou inválida no .env."
        ),
    }
    if not configured or not check_live:
        return info

    try:
        import base64
        from google import genai
        from google.genai import types

        raw_key = settings.google_api_key.get_secret_value()  # type: ignore[union-attr]
        client = genai.Client(api_key=raw_key)
        names = [str(getattr(m, "name", "") or "") for m in client.models.list()]
        img_models = [
            n
            for n in names
            if any(tok in n.lower() for tok in ("image", "imagen", "nano-banana"))
        ]
        llm_ok = any(settings.gemini_llm_model in n for n in names)
        img_listed = any(effective_image_model in n for n in names) or bool(img_models)
        info["live_checked"] = True
        info["llm_model_available"] = llm_ok
        info["available_image_models"] = [n.replace("models/", "", 1) for n in img_models[:10]] or candidate_models

        if not probe_generation:
            info["nano_banana_available"] = img_listed if ai_image_enabled else False
            info["diagnostic_message"] = (
                f"Gemini ativo ({settings.gemini_llm_model}) — imagens próprias do cliente em uso; geração por IA desligada."
                if not ai_image_enabled
                else f"Credencial conectada ({len(img_models)} modelo(s) de imagem listados)."
            )
            return info

        # Teste real minimo de Texto/Visao (funciona no Free Tier sem faturamento)
        try:
            client.models.generate_content(model=settings.gemini_llm_model, contents=["Responda OK"])
            info["llm_working"] = True
        except Exception as llm_exc:
            info["llm_working"] = False
            classified_llm = classify_gemini_error(
                llm_exc,
                context="validar texto e visão Gemini",
                model_name=settings.gemini_llm_model,
            )
            info["diagnostic_message"] = classified_llm.message
            return info

        # So testa geracao paga de imagens se o admin ativou a opcao ou solicitou probe_image explicitamente
        should_probe_img = bool(ai_image_enabled or probe_image)
        if not should_probe_img:
            info["image_generation_working"] = None
            info["nano_banana_available"] = False
            info["image_quota_status"] = "disabled_optional"
            info["diagnostic_message"] = (
                f"Gemini ativo ✓ Visão, Chat e Otimização de Textos funcionando ({settings.gemini_llm_model}). "
                "Geração de imagens por IA está desligada (opcional); os produtos usam as fotos enviadas pelo cliente."
            )
            return info

        probe_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAoAAAAKCAIAAAACUFjqAAAADklEQVR4nGP4z8CAB+UAfV8B/Z0QWwAAAABJRU5ErkJggg=="
        )
        img_part = types.Part.from_bytes(data=probe_png, mime_type="image/png")
        last_img_err: Exception | None = None
        working_model: str | None = None

        for cand_model in candidate_models:
            try:
                client.models.generate_content(
                    model=cand_model,
                    contents=["White studio background", img_part],
                    config=types.GenerateContentConfig(
                        response_modalities=["IMAGE", "TEXT"],
                        temperature=0.1,
                    ),
                )
                working_model = cand_model
                break
            except Exception as img_exc:
                classified_img = classify_gemini_error(
                    img_exc,
                    context="gerar imagem com Nano Banana",
                    model_name=cand_model,
                )
                last_img_err = classified_img
                if getattr(classified_img, "error_code", "") == "CONFIGURATION_ERROR" and "model" not in (classified_img.details or {}):
                    break

        if working_model:
            info["image_generation_working"] = True
            info["nano_banana_available"] = True
            info["working_image_model"] = working_model
            info["image_quota_status"] = "ok"
            info["diagnostic_message"] = (
                f"Visão/Copy ({settings.gemini_llm_model}) e geração de imagens ({working_model}) ativos ✓"
            )
        else:
            info["image_generation_working"] = False
            info["nano_banana_available"] = False
            err_details = getattr(last_img_err, "details", {}) or {}
            quota_type = str(err_details.get("quota_type") or "")
            if quota_type == "free_tier_zero_limit":
                info["image_quota_status"] = "free_tier_zero_limit"
                info["diagnostic_message"] = (
                    f"Visão e Copy estão ATIVOS ({settings.gemini_llm_model}), "
                    "mas a geração de imagem opcional exige plano pago no Google AI Studio (limit: 0 no Free Tier)."
                )
            else:
                info["image_quota_status"] = "quota_exceeded" if err_details.get("status") == 429 else "error"
                info["diagnostic_message"] = (
                    getattr(last_img_err, "message", None)
                    or "Não foi possível gerar imagem opcional no Gemini."
                )
    except Exception as exc:
        classified = classify_gemini_error(
            exc,
            context="verificar modelos Gemini",
            model_name=settings.gemini_llm_model,
        )
        info["live_checked"] = True
        info["nano_banana_available"] = False
        info["image_generation_working"] = False
        info["image_quota_status"] = "error"
        info["diagnostic_message"] = classified.message
    return info


@router.get(
    "/gemini-status",
    summary="Inspect Gemini API configuration and live model availability (Admin only)",
)
def get_gemini_integration_status(
    live: bool = Query(default=False),
    probe: bool = Query(default=False),
    probe_image: bool = Query(default=False),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return _build_gemini_ai_status(
        settings,
        db=db,
        check_live=live,
        probe_generation=probe,
        probe_image=probe_image,
    )


@router.put(
    "/gemini-config",
    summary="Persist optional AI image toggle and preferred model in SQL store settings (Admin only)",
)
def update_gemini_image_model_preference(
    payload: GeminiConfigUpdateRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    import re

    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is None:
        store_config_service.update_store_settings(
            db,
            payload={},
            actor_user=admin_user,
            settings=settings,
        )
        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        assert row is not None

    tokens = dict(row.theme_tokens_json or {})
    before_state = {
        "image_model": tokens.get("gemini_image_model_override") or settings.gemini_image_model,
        "ai_image_generation_enabled": bool(tokens.get("ai_image_generation_enabled", False)),
    }

    if payload.image_model is not None:
        clean_model = payload.image_model.strip()
        if clean_model.startswith("models/"):
            clean_model = clean_model[len("models/") :]
        if not re.fullmatch(r"[a-zA-Z0-9._:-]{3,80}", clean_model):
            raise DomainValidationError("Identificador de modelo Nano Banana inválido.")
        tokens["gemini_image_model_override"] = clean_model

    if payload.ai_image_generation_enabled is not None:
        tokens["ai_image_generation_enabled"] = bool(payload.ai_image_generation_enabled)

    row.theme_tokens_json = tokens
    row.updated_by_user_id = admin_user.id
    after_state = {
        "image_model": tokens.get("gemini_image_model_override") or settings.gemini_image_model,
        "ai_image_generation_enabled": bool(tokens.get("ai_image_generation_enabled", False)),
    }
    record_audit_log(
        db,
        action="integrations.gemini_config_updated",
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=admin_user,
        before_data=before_state,
        after_data=after_state,
    )
    db.commit()
    store_config_service.invalidate_store_settings_cache(db)
    return _build_gemini_ai_status(settings, db=db, check_live=False)


@router.get(
    "/status",
    summary="Inspect Google Calendar OAuth, Wuzapi WhatsApp, Gemini AI, and routing status (Admin only)",
)
def get_integrations_status(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    _client, cfg = build_wuzapi_client_from_db(db, settings)
    return {
        "gemini_ai": _build_gemini_ai_status(settings, db=db, check_live=False),
        "google_calendar": get_google_connection_status(db, settings),
        "mercadopago": mercadopago_service.get_mercadopago_status(db, settings),
        "wuzapi": serialize_wuzapi_status(cfg, settings),
        "recipients": list_recipients(db),
        "event_types": [
            {"event_type": key, "label": label} for key, label in EVENT_LABELS.items()
        ],
        "dispatch_logs": list_dispatch_logs(db, limit=30),
        "payment_transactions": mercadopago_service.list_payment_transactions(db, limit=25),
    }


@router.get(
    "/mercadopago/authorize",
    summary="Generate Mercado Pago OAuth2 + PKCE URL for client account linking (Admin only)",
)
def mercadopago_authorize(
    request: Request,
    return_to: str = Query(default="/admin"),
    sandbox: bool = Query(default=True),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, str]:
    redirect_uri = settings.mercadopago_redirect_uri or str(
        request.url_for("mercadopago_oauth_callback")
    )
    authorize_url, _state = mercadopago_service.build_mercadopago_authorize_url(
        settings,
        user_id=admin_user.id,
        redirect_uri=redirect_uri,
        return_to=return_to,
        sandbox=sandbox,
    )
    return {"authorize_url": authorize_url, "redirect_uri": redirect_uri}


@router.get(
    "/mercadopago/callback",
    name="mercadopago_oauth_callback",
    summary="Complete Mercado Pago OAuth2 linking and store encrypted tokens (Admin only)",
)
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
                url=f"/conectar-pagamentos?mp_error={safe_err}",
                status_code=status.HTTP_302_FOUND,
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Mercado Pago OAuth error: {error}")

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing OAuth code or state parameter",
        )

    redirect_uri = settings.mercadopago_redirect_uri or str(
        request.url_for("mercadopago_oauth_callback")
    )
    result = mercadopago_service.complete_mercadopago_oauth_callback(
        db,
        settings,
        code=code,
        state=state,
        admin_user=admin_user,
        redirect_uri=redirect_uri,
        transport=_mp_transport(request),
    )
    if wants_html:
        dest = result.get("return_to") or "/admin"
        sep = "&" if "?" in dest else "?"
        suffix = f"{sep}tab=integrations&mp=connected" if dest == "/admin" else f"{sep}mp=connected"
        return RedirectResponse(url=f"{dest}{suffix}", status_code=status.HTTP_302_FOUND)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result)


@router.post(
    "/mercadopago/connect-sandbox",
    summary="Activate express local Sandbox payment projection without external keys (Admin only)",
)
def mercadopago_connect_local_sandbox(
    payload: MercadoPagoSandboxConnectRequest | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    body = payload or MercadoPagoSandboxConnectRequest()
    return mercadopago_service.connect_mercadopago_local_sandbox(
        db,
        settings,
        collector_email=body.collector_email,
        store_label=body.store_label,
        admin_user=admin_user,
    )


@router.post(
    "/mercadopago/connect-token",
    summary="Link direct Mercado Pago Sandbox Access Token manually (Admin only)",
)
def mercadopago_connect_token(
    payload: MercadoPagoTokenConnectRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return mercadopago_service.connect_mercadopago_sandbox_token(
        db,
        settings,
        access_token=payload.access_token,
        public_key=payload.public_key,
        webhook_secret=payload.webhook_secret,
        sandbox_enabled=payload.sandbox_enabled,
        admin_user=admin_user,
        transport=_mp_transport(request),
    )


@router.put(
    "/mercadopago/settings",
    summary="Toggle Mercado Pago Sandbox mode and storefront online checkout (Admin only)",
)
def mercadopago_update_settings(
    payload: MercadoPagoSettingsUpdateRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return mercadopago_service.update_mercadopago_settings(
        db,
        settings,
        sandbox_enabled=payload.sandbox_enabled,
        checkout_enabled=payload.checkout_enabled,
        webhook_secret=payload.webhook_secret,
        admin_user=admin_user,
    )


@router.post(
    "/mercadopago/disconnect",
    summary="Disconnect active Mercado Pago account (Admin only)",
)
def mercadopago_disconnect(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return mercadopago_service.disconnect_mercadopago(
        db,
        settings,
        admin_user=admin_user,
    )


@router.get(
    "/mercadopago/transactions",
    summary="List recent Mercado Pago Sandbox/Production transactions (Admin only)",
)
def mercadopago_transactions(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return {"items": mercadopago_service.list_payment_transactions(db, limit=limit)}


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
        safe_err = quote(str(error).strip()[:80], safe="")
        if wants_html:
            return RedirectResponse(
                url=f"/admin?tab=integrations&google_error={safe_err}",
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


@router.post(
    "/recipients/test",
    summary="Send a test sector notification to active configured WhatsApp recipients (Admin only)",
)
def test_sector_notifications(
    payload: RecipientTestRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    target_events = (
        [payload.event_type.strip().lower()]
        if payload.event_type and payload.event_type.strip()
        else [k for k in EVENT_LABELS.keys() if k != "courier"]
    )
    results: list[dict[str, Any]] = []
    total_sent = 0
    for ev in target_events:
        if ev not in EVENT_LABELS:
            raise DomainValidationError(f"Setor inválido: '{ev}'")
        label = EVENT_LABELS[ev]
        res = dispatch_staff_notification(
            department=ev,
            event_type=ev,
            message=(
                f"ALPHATRIX TESTE DE SETOR ({label})\n"
                "Canal conectado via WhatsApp da loja pronto para receber alertas operacionais."
            ),
            reference_code="TEST-SETOR",
            db=db,
            settings=settings,
            wuzapi_transport=_wuzapi_transport(request),
            commit=True,
        )
        total_sent += int(res.get("wuzapi_sent_count") or 0)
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
        "results": results,
    }


@router.post(
    "/dispatch-logs/retry",
    summary="Retry pending WhatsApp notifications queued in the audit log (Admin only)",
)
def retry_dispatch_logs_now(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    return retry_pending_notifications(
        db,
        settings=settings,
        wuzapi_transport=_wuzapi_transport(request),
        ignore_backoff=True,
    )
