"""Porta de entrada dos avisos do WhatsApp, da Meta e do Mercado Pago.

Todo aviso passa pela conferencia da assinatura antes de ser lido, e o repetido e ignorado.
"""

from __future__ import annotations

from functools import partial
import hashlib
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.channels.adapters import EvolutionAPIAdapter, InstagramChannelAdapter
from app.core.channels.base import IncomingChannelMessage, media_label
from app.core.channels.whatsapp_cloud import (
    parse_meta_failed_statuses,
    parse_meta_whatsapp_payload,
    verify_meta_signature,
    verify_meta_webhook_challenge,
)
from app.database.base import utc_now
from app.database.models import WuzapiConfig
from app.database.session import get_db
from app.exceptions import AuthenticationError
from app.routes.deps import get_app_settings
from app.services import mercadopago_service
from app.services.human_pause import note_team_reply
from app.services.inbound_message_queue import (
    ReplyFailed,
    accept_message,
    answer_after_reading,
    answer_in_queue,
    answer_message,
    conversation_id,
    is_from_team,
)
from app.services.staff_notifications import record_failed_deliveries
from app.services.totp_service import generate_qr_svg_data_uri
from app.services.whatsapp_cloud_service import cloud_settings
from app.services.whatsapp_conversation import conversation_options, media_in
from app.services.wuzapi_service import (
    ai_replies_enabled,
    verify_wuzapi_webhook_token,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/webhooks", tags=["Webhooks"])

# Mensagem ja guardada e a senha para responder
Accepted = tuple[IncomingChannelMessage, tuple[int, int]]
_TEAM_MESSAGE = {"status": "ignored", "reason": "team_number"}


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


def _note_team_reply(db: Session, chat: str, recipient: str) -> None:
    """Em mensagem da propria loja, o cliente e quem recebe."""
    customer = next((jid for jid in (chat, recipient) if jid.lower().endswith("@s.whatsapp.net")), "")
    if phone := _extract_sender_phone(customer):
        note_team_reply(db, f"wuzapi_{phone}")


def _extract_message_text(event: dict[str, Any], payload: dict[str, Any]) -> str:
    msg = event.get("Message") or {}
    if isinstance(msg, dict):
        if msg.get("conversation"):
            return str(msg["conversation"]).strip()
        ext = msg.get("extendedTextMessage") or {}
        if isinstance(ext, dict) and ext.get("text"):
            return str(ext["text"]).strip()
    if payload.get("text"):
        return str(payload["text"]).strip()
    if event.get("Text"):
        return str(event["Text"]).strip()
    return ""


@router.post("/wuzapi", status_code=status.HTTP_200_OK)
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
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            payload = {}

    read = await run_in_threadpool(
        _read_wuzapi_event, request, db, settings, raw_bytes=raw_bytes, payload=payload, form_token=form_token
    )
    if isinstance(read, dict):
        return read
    accepted = await run_in_threadpool(_accept, db, [read], raw_bytes)
    if await _answer_later(request, db, accepted):
        return {"status": "queued", "event_id": read.event_id}
    results = await _answer_all(request, db, settings, accepted, sent_key="reply_sent_via_wuzapi")
    if not results:
        return {"status": "duplicate_ignored", "event_id": read.event_id}
    return {"status": "processed", **results[0]}


_NOT_DIRECT = ("@g.us", "@broadcast", "@newsletter", "status@broadcast")


def _update_session(
    db: Session, event_type: str, event_data: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Estado do pareamento informado pelo Wuzapi. None quando o evento nao e de conexao."""
    if event_type in {"QR", "qr"}:
        raw_qr = str(
            event_data.get("qrCode") or event_data.get("QRCode") or payload.get("qrCodeBase64") or ""
        ).strip()
        if not raw_qr:
            return {"status": "qr_updated"}
        connected, logged_in, outcome, qr_data_uri = True, False, "qr_updated", _parse_wuzapi_qr(raw_qr)
    elif event_type in {"Connected", "PairSuccess"}:
        connected, logged_in, outcome, qr_data_uri = True, True, "session_connected", None
    elif event_type == "LoggedOut":
        connected, logged_in, outcome, qr_data_uri = False, False, "session_disconnected", None
    else:
        return None

    cfg = db.query(WuzapiConfig).order_by(WuzapiConfig.id.asc()).first()
    if cfg is not None:
        cfg.connected = connected
        cfg.logged_in = logged_in
        cfg.last_qr_data_uri = qr_data_uri
        cfg.last_checked_at = utc_now()
        if connected:
            cfg.last_error = None
        if logged_in and (event_data.get("jid") or payload.get("instanceName")):
            cfg.phone_jid = str(event_data.get("jid") or cfg.phone_jid or "")
        db.commit()
    return {"status": outcome}


def _is_own_or_internal(info: dict[str, Any], message: dict[str, Any], payload: dict[str, Any]) -> bool:
    """Grupo, mensagem da propria loja ou aviso interno do WhatsApp."""
    return (
        bool(info.get("IsFromMe"))
        or bool(info.get("IsGroup"))
        or bool(payload.get("isOffline"))
        or str(info.get("Category") or "").lower() == "peer"
        or str(info.get("Type") or "").lower() == "protocol"
        or "protocolMessage" in message
    )


def _direct_jid(info: dict[str, Any], raw_chat: str) -> str:
    """Endereco com telefone de quem escreveu. Vazio quando o WhatsApp so informou um codigo interno."""
    candidates = [
        raw_chat,
        str(info.get("SenderAlt") or "").strip(),
        str(info.get("RecipientAlt") or "").strip(),
        str(info.get("Sender") or "").strip(),
    ]
    return next((jid for jid in candidates if jid.lower().endswith("@s.whatsapp.net")), "")


def _read_wuzapi_event(
    request: Request,
    db: Session,
    settings: Settings,
    *,
    raw_bytes: bytes,
    payload: dict[str, Any],
    form_token: str | None,
) -> dict[str, Any] | IncomingChannelMessage:
    """Confere o segredo e devolve a mensagem a responder, ou o resultado quando nao ha o que responder."""
    provided_token = _extract_provided_token(request, form_token)
    signature = request.headers.get("x-hmac-signature") or ""
    if not verify_wuzapi_webhook_token(db, settings, provided_token, signature=signature, body=raw_bytes):
        raise AuthenticationError("Assinatura ou segredo do webhook Wuzapi inválido.")

    event_type = str(payload.get("type") or payload.get("event_type") or "").strip()
    event_data = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    session_update = _update_session(db, event_type, event_data, payload)
    if session_update is not None:
        return session_update
    if event_type not in {"Message", "message"}:
        return {"status": "ignored", "event_type": event_type or "unknown"}

    def ignored(reason: str) -> dict[str, Any]:
        return {"status": "ignored", "reason": reason}

    info = event_data.get("Info") if isinstance(event_data.get("Info"), dict) else {}
    msg_obj = event_data.get("Message") if isinstance(event_data.get("Message"), dict) else {}
    raw_chat = str(info.get("Chat") or payload.get("from") or "").strip()

    # Bloqueio antes de ler SenderAlt: nunca responder grupos, canais, status, sync ou mensagens proprias
    if _is_own_or_internal(info, msg_obj, payload):
        if info.get("IsFromMe") and not info.get("IsGroup") and "protocolMessage" not in msg_obj:
            _note_team_reply(db, raw_chat, str(info.get("RecipientAlt") or ""))
        return ignored("from_me_group_or_internal_event")
    addresses = (raw_chat, str(info.get("Sender") or ""), str(info.get("BroadcastListOwner") or ""))
    if any(marker in address.lower() for address in addresses for marker in _NOT_DIRECT):
        return ignored("non_direct_group_or_broadcast_chat")

    chat_jid = _direct_jid(info, raw_chat)
    if not chat_jid:
        return ignored("unmapped_or_non_direct_jid")
    sender_phone = _extract_sender_phone(chat_jid)
    if not sender_phone:
        return ignored("invalid_sender")
    # Desligada, a mensagem nem e guardada: o numero pode estar com conversas pessoais
    if not ai_replies_enabled(db):
        return ignored("ai_replies_off")

    media = media_in(msg_obj)
    text = media_label(media) if media else _extract_message_text(event_data, payload)
    if not text:
        return ignored("empty_text")
    payload_hash = hashlib.sha256(raw_bytes or text.encode("utf-8")).hexdigest()
    message = IncomingChannelMessage(
        provider="wuzapi",
        channel="whatsapp_wuzapi",
        event_id=str(info.get("ID") or payload.get("id") or payload_hash)[:128],
        text=text,
        sender_phone_e164=f"+{sender_phone}",
        sender_external_id=sender_phone,
        metadata={"whatsapp_sender_phone": sender_phone, "wuzapi_jid": chat_jid, **({"media": media} if media else {})},
    )
    return _TEAM_MESSAGE if is_from_team(db, message) else message


async def _answer_later(request: Request, db: Session, accepted: list[Accepted]) -> bool:
    """Com espera ou "digitando...", o canal recebe o aceite na hora e a resposta sai depois."""
    if not accepted:
        return False
    options = await run_in_threadpool(conversation_options, db, accepted[0][0].provider)
    if not (options["read_wait"] or options["reply_wait"] or options["typing"]):
        return False
    for message, ticket in accepted:
        await answer_after_reading(request.app, db, ticket, message, options["read_wait"])
    return True


async def _answer(request: Request, db: Session, settings: Settings, accepted: Accepted) -> dict[str, Any] | None:
    """Responde na vez da conversa. Se falhar, a mensagem ja esta guardada; o 503 deixa o canal reenviar."""
    message, ticket = accepted
    try:
        return await answer_in_queue(db, conversation_id(message), partial(answer_message, request.app, db, settings, ticket))
    except ReplyFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Temporary webhook processing failure; retry permitted.",
        ) from exc


def _accept(db: Session, messages: list[IncomingChannelMessage], raw_bytes: bytes) -> list[Accepted]:
    """Guarda todas antes de responder a primeira."""
    return [
        (message, ticket)
        for message in messages
        if (ticket := accept_message(db, message, raw_bytes)) is not None
    ]


async def _answer_all(
    request: Request, db: Session, settings: Settings, accepted: list[Accepted], *, sent_key: str | None
) -> list[dict[str, Any]]:
    """Uma falha nao impede as outras mensagens do mesmo evento."""
    results, failure = [], None
    for item in accepted:
        try:
            answered = await _answer(request, db, settings, item)
        except HTTPException as exc:
            failure = exc
            continue
        if answered is not None:
            sent = answered.pop("reply_sent")
            results.append({**answered, sent_key: sent} if sent_key else answered)
    if failure is not None:
        raise failure
    return results


@router.get("/meta-whatsapp")
def verify_meta_whatsapp_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    settings = cloud_settings(db, settings)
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


@router.post("/meta-whatsapp", status_code=status.HTTP_200_OK)
async def receive_meta_whatsapp_webhook(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    raw_bytes = await request.body()
    read = await run_in_threadpool(_read_meta_events, db, settings, raw_bytes, x_hub_signature_256)
    if isinstance(read, dict):
        return read
    accepted = await run_in_threadpool(_accept, db, read, raw_bytes)
    if await _answer_later(request, db, accepted):
        return {
            "status": "queued",
            "queued_count": len(accepted),
            "duplicates_ignored": len(read) - len(accepted),
        }
    processed = await _answer_all(request, db, settings, accepted, sent_key="reply_sent_via_meta")

    return {
        "status": "processed" if processed else "duplicate_ignored",
        "processed_count": len(processed),
        "duplicates_ignored": len(read) - len(processed),
        "results": processed,
    }


def _read_meta_events(
    db: Session, settings: Settings, raw_bytes: bytes, signature: str | None
) -> dict[str, Any] | list[IncomingChannelMessage]:
    """Confere a assinatura e devolve as mensagens a responder, ou o resultado quando nao ha nenhuma."""
    settings = cloud_settings(db, settings)
    app_secret = (
        settings.meta_whatsapp_app_secret.get_secret_value()
        if settings.meta_whatsapp_app_secret
        else None
    )
    verify_meta_signature(raw_bytes, signature, app_secret=app_secret)

    try:
        payload = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        payload = {}

    payload = payload if isinstance(payload, dict) else {}
    record_failed_deliveries(db, parse_meta_failed_statuses(payload))
    if not settings.meta_whatsapp_token:
        # Desligada no painel: aceita o evento, senao a Meta fica reenviando por 7 dias
        return {"status": "ignored", "reason": "channel_disabled"}
    events = [
        ev
        for ev in parse_meta_whatsapp_payload(payload)
        if ev.metadata.get("phone_number_id") in (None, settings.meta_whatsapp_phone_number_id)
    ]
    if not events:
        return {"status": "ignored", "reason": "no_inbound_messages"}

    return [ev for ev in events if not is_from_team(db, ev)] or _TEAM_MESSAGE


@router.post("/evolution", status_code=status.HTTP_200_OK)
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
    if await run_in_threadpool(is_from_team, db, ev):
        return _TEAM_MESSAGE
    accepted = await run_in_threadpool(_accept, db, [ev], raw_bytes)
    results = await _answer_all(request, db, settings, accepted, sent_key="reply_sent_via_evolution")
    if not results:
        return {"status": "duplicate_ignored", "event_id": ev.event_id}
    return {"status": "processed", **results[0]}


@router.get("/instagram")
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


@router.post("/instagram", status_code=status.HTTP_200_OK)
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

    accepted = await run_in_threadpool(_accept, db, events, raw_bytes)
    processed = await _answer_all(request, db, settings, accepted, sent_key=None)
    return {"status": "processed" if processed else "duplicate_ignored", "results": processed}


@router.post("/mercadopago", status_code=status.HTTP_200_OK)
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
    # Fora da fila das conversas: pagamento nunca espera a IA
    return await run_in_threadpool(
        _handle_mercadopago_event,
        request,
        db,
        settings,
        raw_bytes=raw_bytes,
        x_signature=x_signature,
        x_request_id=x_request_id,
        data_id_query=data_id_query,
        topic=topic,
    )


def _handle_mercadopago_event(
    request: Request,
    db: Session,
    settings: Settings,
    *,
    raw_bytes: bytes,
    x_signature: str | None,
    x_request_id: str | None,
    data_id_query: str | None,
    topic: str | None,
) -> dict[str, Any]:
    """Aviso de pagamento. Sem a assinatura correta, nada e lido.

    O aviso so diz qual pagamento mudou: valor e situacao sao consultados no Mercado Pago.
    """
    try:
        body = json.loads(raw_bytes.decode("utf-8") or "{}")
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}

    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}
    data_id = str(data_id_query or data_obj.get("id") or body.get("id") or "").strip() or None
    event_type = str(topic or body.get("type") or body.get("topic") or "payment").strip().lower()

    webhook_secrets = mercadopago_service.resolve_webhook_secrets(db, settings)
    if not webhook_secrets:
        logger.warning("Webhook do Mercado Pago recusado: assinatura secreta nao configurada.")
        raise AuthenticationError("Assinatura secreta do webhook Mercado Pago não configurada.")
    if not any(
        mercadopago_service.verify_mercadopago_webhook_signature(
            x_signature=x_signature,
            x_request_id=x_request_id,
            data_id=data_id,
            webhook_secret=webhook_secret,
        )
        for webhook_secret in webhook_secrets
    ):
        raise AuthenticationError("Assinatura x-signature do Mercado Pago inválida.")

    # merchant_order traz o id da ordem, nao o de um pagamento; o evento payment cobre a conciliacao
    if event_type and event_type != "payment":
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
