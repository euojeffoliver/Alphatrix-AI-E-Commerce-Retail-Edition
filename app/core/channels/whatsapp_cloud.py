"""Adaptador oficial Meta WhatsApp Cloud API (Graph API v21.0+) com X-Hub-Signature-256."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.core.channels.base import IncomingChannelMessage, normalize_e164_digits
from app.exceptions import AuthenticationError, DomainValidationError, ExternalServiceError

logger = logging.getLogger(__name__)


def verify_meta_webhook_challenge(
    *,
    mode: str | None,
    verify_token: str | None,
    challenge: str | None,
    expected_verify_token: str | None,
) -> str:
    """Valida desafio GET do webhook Meta (`hub.mode`, `hub.verify_token`, `hub.challenge`)."""
    expected = (expected_verify_token or "").strip()
    if not expected:
        raise AuthenticationError("Token de verificação Meta não configurado no servidor.")
    if (mode or "").strip() != "subscribe" or not challenge:
        raise AuthenticationError("Parâmetros de verificação Meta inválidos.")
    if not hmac.compare_digest((verify_token or "").strip(), expected):
        raise AuthenticationError("Verify token do webhook Meta inválido.")
    return challenge


def verify_meta_signature(
    raw_body: bytes,
    signature_header: str | None,
    *,
    app_secret: str | None,
) -> None:
    """Valida assinatura HMAC SHA-256 (`X-Hub-Signature-256`) sobre o corpo bruto."""
    secret = (app_secret or "").strip()
    if not secret:
        raise AuthenticationError("Segredo App Secret Meta não configurado para validar assinatura.")
    header = (signature_header or "").strip()
    if not header.lower().startswith("sha256="):
        raise AuthenticationError("Assinatura X-Hub-Signature-256 ausente ou malformada.")
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.lower(), header.lower()):
        raise AuthenticationError("Assinatura X-Hub-Signature-256 inválida.")


def _validate_meta_media_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        raise DomainValidationError("URL de mídia Meta inválida (HTTPS obrigatório).")
    host = parsed.hostname.lower()
    if host in {"localhost", "metadata.google.internal"}:
        raise DomainValidationError("Host de mídia não permitido.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise DomainValidationError("Endereço IP de mídia não permitido.")
    except ValueError:
        pass
    return url.strip()


def parse_meta_whatsapp_payload(payload: dict[str, Any]) -> list[IncomingChannelMessage]:
    """Extrai mensagens de texto, botoes interativos e imagens de payload Cloud API."""
    events: list[IncomingChannelMessage] = []
    entries = payload.get("entry") if isinstance(payload.get("entry"), list) else []
    for entry in entries:
        changes = entry.get("changes") if isinstance(entry.get("changes"), list) else []
        for change in changes:
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            contacts = {
                normalize_e164_digits(c.get("wa_id")): (c.get("profile") or {}).get("name")
                for c in (value.get("contacts") or [])
                if isinstance(c, dict) and c.get("wa_id")
            }
            messages = value.get("messages") if isinstance(value.get("messages"), list) else []
            for msg in messages:
                if not isinstance(msg, dict):
                    continue
                sender_digits = normalize_e164_digits(msg.get("from"))
                msg_id = str(msg.get("id") or "").strip()
                msg_type = str(msg.get("type") or "text").strip().lower()
                if not sender_digits or not msg_id:
                    continue

                text = ""
                media_id: str | None = None
                media_mime: str | None = None

                if msg_type == "text":
                    text = str((msg.get("text") or {}).get("body") or "").strip()
                elif msg_type == "image":
                    img = msg.get("image") or {}
                    media_id = str(img.get("id") or "").strip() or None
                    media_mime = str(img.get("mime_type") or "image/jpeg").strip()
                    text = str(img.get("caption") or "").strip() or "[Foto enviada no WhatsApp]"
                elif msg_type == "interactive":
                    inter = msg.get("interactive") or {}
                    reply_obj = inter.get("button_reply") or inter.get("list_reply") or {}
                    text = str(reply_obj.get("title") or reply_obj.get("id") or "").strip()
                elif msg_type == "button":
                    btn = msg.get("button") or {}
                    text = str(btn.get("text") or btn.get("payload") or "").strip()

                if not text and not media_id:
                    continue

                events.append(
                    IncomingChannelMessage(
                        provider="meta_whatsapp",
                        channel="whatsapp_meta",
                        event_id=msg_id,
                        sender_phone_e164=f"+{sender_digits}",
                        sender_external_id=sender_digits,
                        sender_name=contacts.get(sender_digits),
                        text=text,
                        media_id=media_id,
                        media_mime_type=media_mime,
                        metadata={
                            "message_type": msg_type,
                            "phone_number_id": (value.get("metadata") or {}).get("phone_number_id"),
                        },
                    )
                )
    return events


class MetaWhatsAppCloudAdapter:
    """Cliente oficial da Meta WhatsApp Cloud API (envio e download seguro de midia)."""

    provider_name = "meta_whatsapp"
    channel_name = "whatsapp_meta"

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

    def _require_credentials(self) -> tuple[str, str, str]:
        token = (
            self.settings.meta_whatsapp_token.get_secret_value().strip()
            if self.settings.meta_whatsapp_token
            else ""
        )
        phone_number_id = (self.settings.meta_whatsapp_phone_number_id or "").strip()
        version = (self.settings.meta_graph_api_version or "v21.0").strip()
        if not token or not phone_number_id:
            raise ExternalServiceError(
                "Credenciais META_WHATSAPP_TOKEN / META_WHATSAPP_PHONE_NUMBER_id não configuradas."
            )
        return token, phone_number_id, version

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]:
        token, phone_number_id, version = self._require_credentials()
        digits = normalize_e164_digits(to_recipient)
        if not digits:
            raise DomainValidationError("Telefone de destino Meta WhatsApp inválido.")
        url = f"https://graph.facebook.com/{version}/{phone_number_id}/messages"
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": digits,
            "type": "text",
            "text": {"preview_url": False, "body": body},
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                resp = client.post(url, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ExternalServiceError(f"Erro HTTP Meta Cloud API: {exc}") from exc

        data = resp.json() if resp.content else {}
        if resp.status_code >= 400:
            raise ExternalServiceError(
                f"Meta Cloud API retornou erro {resp.status_code}",
                details={"status_code": resp.status_code, "body": data},
            )
        msg_id = None
        if isinstance(data, dict) and isinstance(data.get("messages"), list) and data["messages"]:
            msg_id = data["messages"][0].get("id")
        return {"ok": True, "provider": self.provider_name, "external_id": msg_id, "raw": data}

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        """Baixa midia recebida pela Cloud API aplicando limite de tamanho e validacao de host."""
        token, _pnid, version = self._require_credentials()
        headers = {"Authorization": f"Bearer {token}"}
        meta_url = f"https://graph.facebook.com/{version}/{media_id.strip()}"
        try:
            with httpx.Client(timeout=self._timeout, transport=self._transport) as client:
                meta_resp = client.get(meta_url, headers=headers)
                if meta_resp.status_code >= 400:
                    raise ExternalServiceError(
                        f"Falha ao consultar metadados de mídia Meta ({meta_resp.status_code})."
                    )
                meta_json = meta_resp.json()
                dl_url = _validate_meta_media_url(str(meta_json.get("url") or ""))
                mime_type = str(meta_json.get("mime_type") or "image/jpeg")
                bin_resp = client.get(dl_url, headers=headers)
                if bin_resp.status_code >= 400:
                    raise ExternalServiceError(
                        f"Falha ao baixar mídia Meta ({bin_resp.status_code})."
                    )
                content = bin_resp.content
        except httpx.HTTPError as exc:
            raise ExternalServiceError(f"Erro ao baixar mídia Meta Cloud: {exc}") from exc

        if len(content) > self.settings.max_upload_size_bytes:
            raise DomainValidationError("Arquivo de mídia excede o limite máximo permitido.")
        return content, mime_type
