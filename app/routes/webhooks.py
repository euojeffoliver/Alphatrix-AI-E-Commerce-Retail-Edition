"""Webhook de entrada do Wuzapi WhatsApp com validacao de segredo e idempotencia."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Callable

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.chat_service import ChannelEnvelope, ChatService
from app.config import Settings
from app.core.channels.adapters import EvolutionAPIAdapter, InstagramChannelAdapter
from app.core.channels.whatsapp_cloud import (
    MetaWhatsAppCloudAdapter,
    parse_meta_whatsapp_payload,
    verify_meta_signature,
    verify_meta_webhook_challenge,
)
from app.database.base import utc_now
from app.database.models import WebhookProcessedEvent, WuzapiConfig
from app.database.session import get_db
from app.exceptions import AuthenticationError
from app.routes.deps import get_app_settings
from app.services import mercadopago_service
from app.services.staff_notifications import enqueue_outbound_reply_outbox
from app.services.totp_service import generate_qr_svg_data_uri
from app.services.wuzapi_service import (
    build_wuzapi_client_from_db,
    verify_wuzapi_webhook_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])


def _extract_provided_token(request: Request, form_token: str | None) -> str:
    """Extrai segredo apenas de cabecalhos ou corpo POST (nunca via query string na URL)."""
    header_token = (
        request.headers.get("X-Wuzapi-Webhook-Secret")
        or request.headers.get("X-Webhook-Token")
        or request.headers.get("token")
        or ""
    ).strip()
    if header_token:
        return header_token
    auth_hdr = (request.headers.get("Authorization") or "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    if form_token and form_token.strip():
        return form_token.strip()
    return ""


def _parse_wuzapi_qr(raw_qr: str) -> str:
    cleaned = raw_qr.strip()
    if cleaned.startswith("data:image/"):
        return cleaned
    if cleaned.startswith("iVBORw0KGgo") or (len(cleaned) > 400 and " " not in cleaned):
        return f"data:image/png;base64,{cleaned}"
    return generate_qr_svg_data_uri(cleaned, scale=5)


def _extract_sender_phone(jid: str) -> str | None:
    raw = (jid or "").split("@")[0].split(":")[0]
    digits = re.sub(r"\D", "", raw)
    return digits if 8 <= len(digits) <= 15 else None


def _extract_message_text(event: dict[str, Any], payload: dict[str, Any]) -> str:
    msg = event.get("Message") or {}
    if isinstance(msg, dict):
        if msg.get("conversation"):
            return str(msg["conversation"]).strip()
        ext = msg.get("extendedTextMessage") or {}
        if isinstance(ext, dict) and ext.get("text"):
            return str(ext["text"]).strip()
        img = msg.get("imageMessage") or {}
        if isinstance(img, dict) and img.get("caption"):
            return str(img["caption"]).strip()
    if payload.get("text"):
        return str(payload["text"]).strip()
    if event.get("Text"):
        return str(event["Text"]).strip()
    return ""


@router.post(
    "/wuzapi",
    status_code=status.HTTP_200_OK,
    summary="Receive authenticated Wuzapi WhatsApp webhook events (QR, status, messages)",
)
async def receive_wuzapi_webhook(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    content_type = (request.headers.get("content-type") or "").lower()
    form_token: str | None = None
    payload: dict[str, Any] = {}

    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await request.form()
        raw_form_token = form.get("token")
        form_token = str(raw_form_token) if raw_form_token else None
        raw_json_data = form.get("jsonData")
        if raw_json_data:
            payload = json.loads(str(raw_json_data))
        else:
            payload = {k: v for k, v in form.items() if k != "token"}
    else:
        try:
            parsed = json.loads(raw_bytes.decode("utf-8") or "{}")
            payload = parsed if isinstance(parsed, dict) else {}
        except Exception:
            payload = {}

    provided_token = _extract_provided_token(request, form_token)
    if not verify_wuzapi_webhook_token(db, settings, provided_token):
        raise AuthenticationError("Assinatura ou segredo do webhook Wuzapi inválido.")

    event_type = str(payload.get("type") or payload.get("event_type") or "").strip()
    event_data = payload.get("event") if isinstance(payload.get("event"), dict) else payload

    cfg = db.query(WuzapiConfig).order_by(WuzapiConfig.id.asc()).first()

    # Atualiza estado de pareamento/conexao reportado pelo servidor Wuzapi
    if event_type in {"QR", "qr"}:
        raw_qr = str(
            event_data.get("qrCode")
            or event_data.get("QRCode")
            or payload.get("qrCodeBase64")
            or ""
        ).strip()
        if cfg is not None and raw_qr:
            cfg.connected = True
            cfg.logged_in = False
            cfg.last_qr_data_uri = _parse_wuzapi_qr(raw_qr)
            cfg.last_checked_at = utc_now()
            cfg.last_error = None
            db.commit()
        return {"status": "qr_updated"}

    if event_type in {"Connected", "PairSuccess"}:
        if cfg is not None:
            cfg.connected = True
            cfg.logged_in = True
            cfg.last_qr_data_uri = None
            if event_data.get("jid") or payload.get("instanceName"):
                cfg.phone_jid = str(event_data.get("jid") or cfg.phone_jid or "")
            cfg.last_checked_at = utc_now()
            cfg.last_error = None
            db.commit()
        return {"status": "session_connected"}

    if event_type in {"LoggedOut"}:
        if cfg is not None:
            cfg.connected = False
            cfg.logged_in = False
            cfg.last_qr_data_uri = None
            cfg.last_checked_at = utc_now()
            db.commit()
        return {"status": "session_disconnected"}

    if event_type not in {"Message", "message"}:
        return {"status": "ignored", "event_type": event_type or "unknown"}

    info = event_data.get("Info") if isinstance(event_data.get("Info"), dict) else {}
    raw_chat = str(info.get("Chat") or payload.get("from") or "").strip()
    raw_sender = str(info.get("Sender") or "").strip()
    raw_owner = str(info.get("BroadcastListOwner") or "").strip()
    msg_obj = event_data.get("Message") if isinstance(event_data.get("Message"), dict) else {}

    # Bloqueio estrito antes de ler SenderAlt: nunca responder grupos (@g.us), canais, status, sync ou mensagens proprias
    if (
        bool(info.get("IsFromMe"))
        or bool(info.get("IsGroup"))
        or bool(payload.get("isOffline"))
        or str(info.get("Category") or "").lower() == "peer"
        or str(info.get("Type") or "").lower() == "protocol"
        or "protocolMessage" in msg_obj
    ):
        return {"status": "ignored", "reason": "from_me_group_or_internal_event"}

    non_direct_markers = ("@g.us", "@broadcast", "@newsletter", "status@broadcast")
    if any(
        any(marker in field.lower() for marker in non_direct_markers)
        for field in (raw_chat, raw_sender, raw_owner)
        if field
    ):
        return {"status": "ignored", "reason": "non_direct_group_or_broadcast_chat"}

    alt_candidates = [
        str(info.get("SenderAlt") or "").strip(),
        str(info.get("RecipientAlt") or "").strip(),
        raw_sender,
        raw_chat,
    ]
    pn_jid = next((c for c in alt_candidates if c.lower().endswith("@s.whatsapp.net")), "")
    chat_jid = raw_chat if raw_chat.lower().endswith("@s.whatsapp.net") else (pn_jid or raw_chat)
    if not chat_jid or not chat_jid.lower().endswith("@s.whatsapp.net"):
        return {"status": "ignored", "reason": "unmapped_or_non_direct_jid"}

    sender_phone = _extract_sender_phone(chat_jid)
    if not sender_phone:
        return {"status": "ignored", "reason": "invalid_sender"}

    text = _extract_message_text(event_data, payload)
    if not text:
        return {"status": "ignored", "reason": "empty_text"}

    payload_hash = hashlib.sha256(raw_bytes or text.encode("utf-8")).hexdigest()
    msg_id = str(info.get("ID") or payload.get("id") or f"{sender_phone}_{payload_hash[:20]}")[:128]

    if not _claim_webhook_idempotency(
        db, provider="wuzapi", event_id=msg_id, raw_bytes=raw_bytes
    ):
        return {"status": "duplicate_ignored", "event_id": msg_id}

    chat_service: ChatService = request.app.state.chat_service
    envelope = ChannelEnvelope(
        text=text,
        session_id=f"wuzapi_{sender_phone}",
        channel="whatsapp_wuzapi",
        modality="text",
        sender_phone_e164=f"+{sender_phone}",
        sender_external_id=sender_phone,
        storage=getattr(request.app.state, "object_storage", None),
        metadata={"whatsapp_sender_phone": sender_phone, "wuzapi_jid": chat_jid},
    )
    wuzapi_transport = getattr(request.app.state, "wuzapi_http_transport", None)
    google_transport = getattr(request.app.state, "google_http_transport", None)
    chat_resp = _run_claimed_chat_turn(
        db,
        provider="wuzapi",
        event_id=msg_id,
        chat_service=chat_service,
        envelope=envelope,
        google_transport=google_transport,
        wuzapi_transport=wuzapi_transport,
    )

    client, _cfg = build_wuzapi_client_from_db(db, settings, transport=wuzapi_transport)
    sent_back = False
    if client is not None and chat_resp.response:
        sent_back = _deliver_or_queue_reply(
            db,
            provider="wuzapi",
            event_id=msg_id,
            recipient_phone=sender_phone,
            body=chat_resp.response,
            send_fn=lambda: client.send_text_message(phone=sender_phone, body=chat_resp.response),
        )

    return {
        "status": "processed",
        "event_id": msg_id,
        "session_id": chat_resp.session_id,
        "assigned_agent": chat_resp.assigned_agent,
        "reply_sent_via_wuzapi": sent_back,
        "reply": chat_resp.response,
    }


def _claim_webhook_idempotency(
    db: Session,
    *,
    provider: str,
    event_id: str,
    raw_bytes: bytes,
) -> bool:
    """Registra (provider, event_id) com UNIQUE constraint para descartar duplicatas/replay."""
    payload_hash = hashlib.sha256(raw_bytes).hexdigest()
    dedup = WebhookProcessedEvent(
        provider=provider,
        event_id=event_id[:128],
        payload_hash=payload_hash,
    )
    try:
        db.add(dedup)
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def _release_webhook_claim(db: Session, *, provider: str, event_id: str) -> None:
    """Libera claim de idempotencia se o processamento principal falhar antes de concluir."""
    db.rollback()
    db.execute(
        delete(WebhookProcessedEvent).where(
            WebhookProcessedEvent.provider == provider,
            WebhookProcessedEvent.event_id == event_id[:128],
        )
    )
    db.commit()


def _run_claimed_chat_turn(
    db: Session,
    *,
    provider: str,
    event_id: str,
    chat_service: ChatService,
    envelope: ChannelEnvelope,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
) -> Any:
    """Executa turno do chat liberando claim e retornando HTTP 503 se houver falha transitoria."""
    try:
        return chat_service.process_message(
            db,
            envelope=envelope,
            google_transport=google_transport,
            wuzapi_transport=wuzapi_transport,
        )
    except Exception as exc:
        _release_webhook_claim(db, provider=provider, event_id=event_id)
        logger.exception("Falha transitoria ao processar webhook %s (%s): %s", provider, event_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Temporary webhook processing failure; retry permitted.",
        ) from exc


def _deliver_or_queue_reply(
    db: Session,
    *,
    provider: str,
    event_id: str,
    recipient_phone: str,
    body: str,
    send_fn: Callable[[], Any],
) -> bool:
    """Envia resposta de webhook ou grava no outbox `pending_retry` se o gateway falhar."""
    try:
        send_fn()
        return True
    except Exception as exc:
        logger.warning(
            "Falha ao enviar resposta via %s para %s (enfileirado no outbox): %s",
            provider,
            recipient_phone,
            exc,
        )
        enqueue_outbound_reply_outbox(
            db,
            provider=provider,
            recipient_phone=recipient_phone,
            message=body,
            event_id=event_id,
            error_message=str(exc),
        )
        db.commit()
        return False


@router.get(
    "/meta-whatsapp",
    summary="Verify Meta WhatsApp Cloud API webhook subscription challenge",
)
def verify_meta_whatsapp_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    expected = (
        settings.meta_whatsapp_verify_token.get_secret_value()
        if settings.meta_whatsapp_verify_token
        else None
    )
    verified_challenge = verify_meta_webhook_challenge(
        mode=mode,
        verify_token=verify_token,
        challenge=challenge,
        expected_verify_token=expected,
    )
    return PlainTextResponse(content=verified_challenge, status_code=status.HTTP_200_OK)


@router.post(
    "/meta-whatsapp",
    status_code=status.HTTP_200_OK,
    summary="Receive Meta WhatsApp Cloud API events verified via X-Hub-Signature-256",
)
async def receive_meta_whatsapp_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    app_secret = (
        settings.meta_whatsapp_app_secret.get_secret_value()
        if settings.meta_whatsapp_app_secret
        else None
    )
    verify_meta_signature(raw_bytes, x_hub_signature_256, app_secret=app_secret)

    try:
        payload = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        payload = {}

    events = parse_meta_whatsapp_payload(payload if isinstance(payload, dict) else {})
    if not events:
        return {"status": "ignored", "reason": "no_inbound_messages"}

    meta_transport = getattr(request.app.state, "meta_whatsapp_transport", None)
    adapter = MetaWhatsAppCloudAdapter(settings=settings, transport=meta_transport)
    chat_service: ChatService = request.app.state.chat_service
    object_storage = getattr(request.app.state, "object_storage", None)

    processed: list[dict[str, Any]] = []
    duplicates = 0
    for ev in events:
        if not _claim_webhook_idempotency(
            db, provider="meta_whatsapp", event_id=ev.event_id, raw_bytes=raw_bytes
        ):
            duplicates += 1
            continue

        media_bytes: bytes | None = None
        media_mime: str | None = ev.media_mime_type
        if ev.media_id and settings.meta_whatsapp_token and settings.meta_whatsapp_phone_number_id:
            try:
                media_bytes, media_mime = adapter.download_media(ev.media_id)
            except Exception as exc:
                logger.warning("Falha ao baixar mídia Meta %s: %s", ev.media_id, exc)

        envelope = ChannelEnvelope(
            text=ev.text,
            session_id=f"meta_{(ev.sender_external_id or 'anon')[:64]}",
            channel="whatsapp_meta",
            modality="image" if ev.media_id else "text",
            sender_phone_e164=ev.sender_phone_e164,
            sender_external_id=ev.sender_external_id,
            media_bytes=media_bytes,
            media_mime_type=media_mime,
            media_filename=f"{ev.event_id}.jpg" if ev.media_id else None,
            storage=object_storage,
            metadata={
                **ev.metadata,
                "whatsapp_sender_phone": ev.sender_external_id or "",
            },
        )
        chat_resp = _run_claimed_chat_turn(
            db,
            provider="meta_whatsapp",
            event_id=ev.event_id,
            chat_service=chat_service,
            envelope=envelope,
        )

        sent_back = False
        if (
            ev.sender_external_id
            and chat_resp.response
            and settings.meta_whatsapp_token
            and settings.meta_whatsapp_phone_number_id
        ):
            sent_back = _deliver_or_queue_reply(
                db,
                provider="meta_whatsapp",
                event_id=ev.event_id,
                recipient_phone=ev.sender_external_id,
                body=chat_resp.response,
                send_fn=lambda: adapter.send_text_message(
                    to_recipient=ev.sender_external_id or "",
                    body=chat_resp.response,
                ),
            )

        processed.append(
            {
                "event_id": ev.event_id,
                "session_id": chat_resp.session_id,
                "assigned_agent": chat_resp.assigned_agent,
                "reply_sent_via_meta": sent_back,
                "reply": chat_resp.response,
            }
        )

    return {
        "status": "processed" if processed else "duplicate_ignored",
        "processed_count": len(processed),
        "duplicates_ignored": duplicates,
        "results": processed,
    }


@router.post(
    "/evolution",
    status_code=status.HTTP_200_OK,
    summary="Receive optional Evolution API webhook events (dev/homologation adapter)",
)
async def receive_evolution_webhook(
    request: Request,
    apikey: str | None = Header(default=None, alias="apikey"),
    x_webhook_secret: str | None = Header(default=None, alias="X-Webhook-Secret"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    EvolutionAPIAdapter.verify_webhook_secret(
        provided_secret=x_webhook_secret or apikey,
        settings=settings,
    )
    try:
        payload = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        payload = {}

    ev = EvolutionAPIAdapter.parse_webhook_payload(payload if isinstance(payload, dict) else {})
    if ev is None:
        return {"status": "ignored", "reason": "non_direct_or_unsupported_event"}

    if not _claim_webhook_idempotency(
        db, provider="evolution", event_id=ev.event_id, raw_bytes=raw_bytes
    ):
        return {"status": "duplicate_ignored", "event_id": ev.event_id}

    chat_service: ChatService = request.app.state.chat_service
    envelope = ChannelEnvelope(
        text=ev.text,
        session_id=f"evo_{(ev.sender_external_id or 'anon')[:64]}",
        channel="whatsapp_evolution",
        modality="text",
        sender_phone_e164=ev.sender_phone_e164,
        sender_external_id=ev.sender_external_id,
        storage=getattr(request.app.state, "object_storage", None),
        metadata={"whatsapp_sender_phone": ev.sender_external_id or "", **ev.metadata},
    )
    chat_resp = _run_claimed_chat_turn(
        db,
        provider="evolution",
        event_id=ev.event_id,
        chat_service=chat_service,
        envelope=envelope,
    )

    sent_back = False
    if (
        ev.sender_external_id
        and chat_resp.response
        and settings.evolution_base_url
        and settings.evolution_api_key
        and settings.evolution_instance
    ):
        evo_transport = getattr(request.app.state, "evolution_http_transport", None)
        adapter = EvolutionAPIAdapter(settings=settings, transport=evo_transport)
        sent_back = _deliver_or_queue_reply(
            db,
            provider="evolution",
            event_id=ev.event_id,
            recipient_phone=ev.sender_external_id,
            body=chat_resp.response,
            send_fn=lambda: adapter.send_text_message(
                to_recipient=ev.sender_external_id or "",
                body=chat_resp.response,
            ),
        )

    return {
        "status": "processed",
        "event_id": ev.event_id,
        "session_id": chat_resp.session_id,
        "assigned_agent": chat_resp.assigned_agent,
        "reply_sent_via_evolution": sent_back,
        "reply": chat_resp.response,
    }


@router.get(
    "/instagram",
    summary="Verify Instagram Messaging webhook subscription challenge",
)
def verify_instagram_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    expected = (
        settings.instagram_verify_token.get_secret_value()
        if settings.instagram_verify_token
        else None
    )
    verified = verify_meta_webhook_challenge(
        mode=mode,
        verify_token=verify_token,
        challenge=challenge,
        expected_verify_token=expected,
    )
    return PlainTextResponse(content=verified, status_code=status.HTTP_200_OK)


@router.post(
    "/instagram",
    status_code=status.HTTP_200_OK,
    summary="Receive Instagram Messaging contract webhook using shared Conversation Engine",
)
async def receive_instagram_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    InstagramChannelAdapter.verify_signature(raw_bytes, x_hub_signature_256, settings)
    try:
        payload = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        payload = {}

    events = InstagramChannelAdapter.parse_webhook_payload(payload if isinstance(payload, dict) else {})
    if not events:
        return {"status": "ignored", "reason": "no_inbound_messages"}

    chat_service: ChatService = request.app.state.chat_service
    processed: list[dict[str, Any]] = []
    for ev in events:
        if not _claim_webhook_idempotency(
            db, provider="instagram", event_id=ev.event_id, raw_bytes=raw_bytes
        ):
            continue
        chat_resp = _run_claimed_chat_turn(
            db,
            provider="instagram",
            event_id=ev.event_id,
            chat_service=chat_service,
            envelope=ChannelEnvelope(
                text=ev.text,
                session_id=f"ig_{(ev.sender_external_id or 'anon')[:64]}",
                channel="instagram",
                modality="text",
                sender_external_id=ev.sender_external_id,
                metadata=ev.metadata,
            ),
        )
        processed.append(
            {
                "event_id": ev.event_id,
                "session_id": chat_resp.session_id,
                "assigned_agent": chat_resp.assigned_agent,
                "reply": chat_resp.response,
            }
        )
    return {"status": "processed" if processed else "duplicate_ignored", "results": processed}


@router.post(
    "/mercadopago",
    status_code=status.HTTP_200_OK,
    summary="Receive Mercado Pago webhook payment notifications with x-signature HMAC and idempotency",
)
async def receive_mercadopago_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    x_request_id: str | None = Header(default=None, alias="X-Request-Id"),
    data_id_query: str | None = Query(default=None, alias="data.id"),
    topic: str | None = Query(default=None, alias="type"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    try:
        body = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}

    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
    data_id = str(data_id_query or data_obj.get("id") or body.get("id") or "").strip() or None
    event_type = str(topic or body.get("type") or body.get("topic") or "payment").strip().lower()

    webhook_secret = mercadopago_service.resolve_webhook_secret(db, settings)
    if settings.app_env == "production" and not webhook_secret:
        raise AuthenticationError("MERCADOPAGO_WEBHOOK_SECRET obrigatório em produção.")
    if webhook_secret:
        if not mercadopago_service.verify_mercadopago_webhook_signature(
            x_signature=x_signature,
            x_request_id=x_request_id,
            data_id=data_id,
            webhook_secret=webhook_secret,
        ):
            raise AuthenticationError("Assinatura x-signature do Mercado Pago inválida.")

    if event_type and event_type not in {"payment", "merchant_order"}:
        return {"status": "ignored", "reason": f"unsupported_topic:{event_type}"}

    action = str(body.get("action") or "payment.updated").strip()
    event_id = (
        (x_request_id or "").strip()
        or str(body.get("id") or "").strip()
        or (f"{action}:{data_id}" if data_id else "")
    )
    return mercadopago_service.reconcile_mercadopago_payment(
        db,
        settings,
        data_id=data_id,
        event_id=event_id or None,
        raw_payload=body,
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
        mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
    )
