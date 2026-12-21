"""Adaptadores opcionais para Wuzapi, Evolution API e Instagram Messaging."""

from __future__ import annotations

import hmac
import logging
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.channels.base import IncomingChannelMessage, normalize_e164_digits
from app.core.channels.whatsapp_cloud import verify_meta_signature
from app.exceptions import AuthenticationError, DomainValidationError, ExternalServiceError
from app.services.wuzapi_service import build_wuzapi_client_from_db, validate_wuzapi_url

logger = logging.getLogger(__name__)


class WuzapiChannelAdapter:
    """Adaptador multicanal que delega ao cliente Wuzapi configurado no banco/.env."""

    provider_name = "wuzapi"
    channel_name = "whatsapp_wuzapi"

    def __init__(
        self,
        db: Session,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.db = db
        self.settings = settings or get_settings()
        self.transport = transport

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]:
        client, _cfg = build_wuzapi_client_from_db(self.db, self.settings, transport=self.transport)
        if client is None:
            return {"ok": False, "provider": self.provider_name, "error": "Wuzapi não configurado."}
        res = client.send_text_message(phone=normalize_e164_digits(to_recipient), body=body)
        data_obj = res.get("data") if isinstance(res.get("data"), dict) else res
        ext_id = data_obj.get("Id") or data_obj.get("id") or res.get("id")
        return {"ok": True, "provider": self.provider_name, "external_id": ext_id, "raw": res}


class EvolutionAPIAdapter:
    """Adaptador opcional para Evolution API (homologacao e dev com webhooks padronizados)."""

    provider_name = "evolution"
    channel_name = "whatsapp_evolution"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 12.0,
    ) -> None:
        self.settings = settings or get_settings()
        self._transport = transport
        self._timeout = timeout_seconds

    @staticmethod
    def verify_webhook_secret(
        *,
        provided_secret: str | None,
        settings: Settings,
    ) -> None:
        expected = (
            settings.evolution_webhook_secret.get_secret_value().strip()
            if settings.evolution_webhook_secret
            else (
                settings.evolution_api_key.get_secret_value().strip()
                if settings.evolution_api_key
                else ""
            )
        )
        if not expected:
            raise AuthenticationError("Segredo webhook da Evolution API não configurado.")
        if not hmac.compare_digest((provided_secret or "").strip(), expected):
            raise AuthenticationError("Segredo do webhook Evolution API inválido.")

    @staticmethod
    def parse_webhook_payload(payload: dict[str, Any]) -> IncomingChannelMessage | None:
        """Normaliza evento `messages.upsert` da Evolution API bloqueando grupos e `fromMe`."""
        event = str(payload.get("event") or "").strip().lower()
        if event and event not in {"messages.upsert", "messages_upsert"}:
            return None
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        key = data.get("key") if isinstance(data.get("key"), dict) else {}
        remote_jid = str(key.get("remoteJid") or payload.get("sender") or "").strip()
        if bool(key.get("fromMe")) or not remote_jid or remote_jid.endswith("@g.us"):
            return None
        if "@broadcast" in remote_jid or "@newsletter" in remote_jid:
            return None

        sender_digits = normalize_e164_digits(remote_jid)
        if not sender_digits:
            return None
        msg_obj = data.get("message") if isinstance(data.get("message"), dict) else {}
        img_obj = msg_obj.get("imageMessage") if isinstance(msg_obj.get("imageMessage"), dict) else None
        text = str(
            msg_obj.get("conversation")
            or (msg_obj.get("extendedTextMessage") or {}).get("text")
            or (img_obj or {}).get("caption")
            or payload.get("text")
            or ""
        ).strip()
        if not text and img_obj is None:
            return None

        msg_id = str(key.get("id") or data.get("id") or "").strip()
        if not msg_id:
            return None

        return IncomingChannelMessage(
            provider="evolution",
            channel="whatsapp_evolution",
            event_id=msg_id,
            sender_phone_e164=f"+{sender_digits}",
            sender_external_id=sender_digits,
            sender_name=str(data.get("pushName") or "").strip() or None,
            text=text or "[Foto enviada no WhatsApp]",
            media_mime_type=(img_obj or {}).get("mimetype"),
            metadata={"instance": payload.get("instance"), "remote_jid": remote_jid},
        )

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]:
        base = (self.settings.evolution_base_url or "").strip()
        api_key = (
            self.settings.evolution_api_key.get_secret_value().strip()
            if self.settings.evolution_api_key
            else ""
        )
        instance = (self.settings.evolution_instance or "").strip()
        if not base or not api_key or not instance:
            raise ExternalServiceError("Evolution API não configurada em .env.")
        url = f"{validate_wuzapi_url(base)}/message/sendText/{instance}"
        digits = normalize_e164_digits(to_recipient)
        if not digits:
            raise DomainValidationError("Número Evolution inválido.")
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                resp = client.post(
                    url,
                    headers={"apikey": api_key, "Content-Type": "application/json"},
                    json={"number": digits, "text": body},
                )
        except httpx.HTTPError as exc:
            raise ExternalServiceError(f"Erro HTTP Evolution API: {exc}") from exc
        if resp.status_code >= 400:
            raise ExternalServiceError(f"Evolution API retornou HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        return {"ok": True, "provider": self.provider_name, "raw": data}


class InstagramChannelAdapter:
    """Adaptador de contrato Instagram Messaging conectando no mesmo ChatService/Engine."""

    provider_name = "instagram"
    channel_name = "instagram"

    @staticmethod
    def verify_signature(raw_body: bytes, signature_header: str | None, settings: Settings) -> None:
        secret = (
            settings.instagram_app_secret.get_secret_value()
            if settings.instagram_app_secret
            else None
        )
        verify_meta_signature(raw_body, signature_header, app_secret=secret)

    @staticmethod
    def parse_webhook_payload(payload: dict[str, Any]) -> list[IncomingChannelMessage]:
        events: list[IncomingChannelMessage] = []
        for entry in payload.get("entry") or []:
            for msg_event in entry.get("messaging") or []:
                msg = msg_event.get("message") or {}
                if msg.get("is_echo"):
                    continue
                sender_id = str((msg_event.get("sender") or {}).get("id") or "").strip()
                text = str(msg.get("text") or "").strip()
                mid = str(msg.get("mid") or "").strip()
                if not sender_id or not mid or not text:
                    continue
                events.append(
                    IncomingChannelMessage(
                        provider="instagram",
                        channel="instagram",
                        event_id=mid,
                        sender_phone_e164=None,
                        sender_external_id=sender_id,
                        text=text,
                        metadata={"ig_sender_id": sender_id},
                    )
                )
        return events

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]:
        return {
            "ok": True,
            "provider": self.provider_name,
            "queued_contract_reply": body,
            "recipient": to_recipient,
        }
