"""Webhook de entrada do Wuzapi WhatsApp com validacao de segredo e idempotencia."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.chat_service import ChannelEnvelope, ChatService
from app.config import Settings
from app.database.base import utc_now
from app.database.models import WebhookProcessedEvent, WuzapiConfig
from app.database.session import get_db
from app.exceptions import AuthenticationError
from app.routes.deps import get_app_settings
from app.services.totp_service import generate_qr_svg_data_uri
from app.services.wuzapi_service import (
    build_wuzapi_client_from_db,
    verify_wuzapi_webhook_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])


def _extract_provided_token(request: Request, query_token: str | None, form_token: str | None) -> str:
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
    if query_token and query_token.strip():
        return query_token.strip()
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
    token: str | None = Query(default=None),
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

    provided_token = _extract_provided_token(request, token, form_token)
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

    # Garante idempotencia caso o Wuzapi reenvie o mesmo evento de mensagem
    dedup = WebhookProcessedEvent(
        provider="wuzapi",
        event_id=msg_id,
        payload_hash=payload_hash,
    )
    try:
        db.add(dedup)
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "duplicate_ignored", "event_id": msg_id}

    chat_service: ChatService = request.app.state.chat_service
    envelope = ChannelEnvelope(
        text=text,
        session_id=f"wuzapi_{sender_phone}",
        channel="whatsapp_wuzapi",
        modality="text",
        metadata={"whatsapp_sender_phone": sender_phone, "wuzapi_jid": chat_jid},
    )
    wuzapi_transport = getattr(request.app.state, "wuzapi_http_transport", None)
    google_transport = getattr(request.app.state, "google_http_transport", None)
    chat_resp = chat_service.process_message(
        db,
        envelope=envelope,
        google_transport=google_transport,
        wuzapi_transport=wuzapi_transport,
    )
    client, _cfg = build_wuzapi_client_from_db(db, settings, transport=wuzapi_transport)
    sent_back = False
    if client is not None and chat_resp.response:
        try:
            client.send_text_message(phone=sender_phone, body=chat_resp.response)
            sent_back = True
        except Exception as exc:
            logger.warning("Falha ao responder cliente %s via Wuzapi: %s", sender_phone, exc)

    return {
        "status": "processed",
        "event_id": msg_id,
        "session_id": chat_resp.session_id,
        "assigned_agent": chat_resp.assigned_agent,
        "reply_sent_via_wuzapi": sent_back,
        "reply": chat_resp.response,
    }
