"""API oficial do WhatsApp, da Meta, com a assinatura de cada mensagem conferida."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.core.channels.base import (
    IncomingChannelMessage,
    is_whatsapp_user_id,
    media_label,
    normalize_e164_digits,
)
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


def _message_content(msg: dict[str, Any], msg_type: str) -> tuple[str, dict[str, Any] | None]:
    """Texto da mensagem e, em foto ou audio, os dados para baixar o arquivo depois."""
    node = msg.get(msg_type) or {}
    if msg_type == "text":
        return str(node.get("body") or "").strip(), None
    if msg_type == "button":
        return str(node.get("text") or node.get("payload") or "").strip(), None
    if msg_type == "interactive":
        reply = node.get("button_reply") or node.get("list_reply") or {}
        return str(reply.get("title") or reply.get("id") or "").strip(), None
    media_id = str(node.get("id") or "").strip() if msg_type in {"image", "audio"} else ""
    if not media_id:
        return "", None
    # O arquivo so e baixado na hora de responder; a Meta nao informa a duracao
    media = {
        "kind": msg_type,
        "caption": str(node.get("caption") or "").strip(),
        "seconds": 0,
        "file": {"Id": media_id, "Mimetype": str(node.get("mime_type") or ""), "FileLength": 0},
    }
    return media_label(media), media


def _contact_names(value: dict[str, Any]) -> dict[str, str | None]:
    return {
        key: (contact.get("profile") or {}).get("name")
        for contact in (value.get("contacts") or [])
        if isinstance(contact, dict)
        for key in (normalize_e164_digits(contact.get("wa_id")), contact.get("user_id"))
        if key
    }


def _read_meta_message(
    msg: dict[str, Any], value: dict[str, Any], names: dict[str, str | None]
) -> IncomingChannelMessage | None:
    """Mensagem direta com algo para responder; None para grupo, tipo desconhecido ou sem remetente."""
    sender_digits = normalize_e164_digits(msg.get("from"))
    # Quem usa nome de usuario no WhatsApp pode chegar sem telefone, so com este ID
    user_id = str(msg.get("from_user_id") or "").strip()
    sender = sender_digits or (user_id if is_whatsapp_user_id(user_id) else "")
    msg_id = str(msg.get("id") or "").strip()
    if not sender or not msg_id or msg.get("group_id"):
        return None
    msg_type = str(msg.get("type") or "text").strip().lower()
    text, media = _message_content(msg, msg_type)
    if not text:
        return None
    return IncomingChannelMessage(
        provider="meta_whatsapp",
        channel="whatsapp_meta",
        event_id=msg_id,
        sender_phone_e164=f"+{sender_digits}" if sender_digits else None,
        sender_external_id=sender,
        sender_name=names.get(sender),
        text=text,
        metadata={
            "message_type": msg_type,
            "phone_number_id": (value.get("metadata") or {}).get("phone_number_id"),
            **({"media": media} if media else {}),
        },
    )


def _list_in(source: dict[str, Any], key: str) -> list[Any]:
    found = source.get(key)
    return found if isinstance(found, list) else []


def parse_meta_whatsapp_payload(payload: dict[str, Any]) -> list[IncomingChannelMessage]:
    """Separa texto, botao, foto e audio do que a Meta envia."""
    events: list[IncomingChannelMessage] = []
    for entry in _list_in(payload, "entry"):
        for change in _list_in(entry, "changes"):
            value = change.get("value") if isinstance(change.get("value"), dict) else {}
            names = _contact_names(value)
            for msg in _list_in(value, "messages"):
                event = _read_meta_message(msg, value, names) if isinstance(msg, dict) else None
                if event is not None:
                    events.append(event)
    return events


def parse_meta_failed_statuses(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """(id da mensagem, motivo) do que a Meta aceitou e depois nao conseguiu entregar."""
    failed: list[tuple[str, str]] = []
    for entry in payload.get("entry") or []:
        for change in (entry.get("changes") if isinstance(entry, dict) else None) or []:
            value = change.get("value") if isinstance(change, dict) else None
            for item in (value.get("statuses") if isinstance(value, dict) else None) or []:
                if not isinstance(item, dict) or item.get("status") != "failed" or not item.get("id"):
                    continue
                error = next((e for e in item.get("errors") or [] if isinstance(e, dict)), {})
                failed.append(
                    (str(item["id"]), f"Meta {error.get('code') or ''}: {error.get('title') or 'não entregue'}")
                )
    return failed


class MetaWhatsAppCloudAdapter:
    """Envia mensagens e baixa fotos e audios pela API da Meta."""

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
        version = (self.settings.meta_graph_api_version or "v27.0").strip()
        if not token or not phone_number_id:
            raise ExternalServiceError(
                "Credenciais META_WHATSAPP_TOKEN / META_WHATSAPP_PHONE_NUMBER_id não configuradas."
            )
        return token, phone_number_id, version

    def send_text_message(self, *, to_recipient: str, body: str) -> dict[str, Any]:
        return self._send(to_recipient, {"type": "text", "text": {"preview_url": False, "body": body}})

    def send_link_button(self, *, to_recipient: str, body: str, label: str, url: str) -> dict[str, Any]:
        """Texto com um botao que abre o endereco. Como todo texto livre, so vale dentro das 24 h."""
        action = {"name": "cta_url", "parameters": {"display_text": label, "url": url}}
        return self._send(
            to_recipient,
            {"type": "interactive", "interactive": {"type": "cta_url", "body": {"text": body}, "action": action}},
        )

    def send_template_message(
        self, *, to_recipient: str, name: str, language: str, parameters: list[str]
    ) -> dict[str, Any]:
        """Modelo aprovado pela Meta, unico formato aceito fora da janela de 24 h."""
        components = [
            {"type": "body", "parameters": [{"type": "text", "text": text} for text in parameters]}
        ]
        return self._send(
            to_recipient,
            {
                "type": "template",
                "template": {"name": name, "language": {"code": language}, "components": components},
            },
        )

    def send_typing(self, *, message_id: str) -> None:
        """Mostra "digitando..." por ate 25 s, ou ate a resposta. A Meta tambem marca a mensagem como lida."""
        self._post({"status": "read", "message_id": message_id, "typing_indicator": {"type": "text"}})

    def _send(self, to_recipient: str, content: dict[str, Any]) -> dict[str, Any]:
        if is_whatsapp_user_id(to_recipient):
            target = {"recipient": to_recipient}
        elif digits := normalize_e164_digits(to_recipient):
            target = {"to": digits}
        else:
            raise DomainValidationError("Telefone de destino Meta WhatsApp inválido.")
        data = self._post({"recipient_type": "individual", **target, **content})
        msg_id = None
        if isinstance(data, dict) and isinstance(data.get("messages"), list) and data["messages"]:
            msg_id = data["messages"][0].get("id")
        return {"ok": True, "provider": self.provider_name, "external_id": msg_id, "raw": data}

    def _post(self, content: dict[str, Any]) -> Any:
        token, phone_number_id, version = self._require_credentials()
        url = f"https://graph.facebook.com/{version}/{phone_number_id}/messages"
        payload = {"messaging_product": "whatsapp", **content}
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
        return data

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
                if int(meta_json.get("file_size") or 0) > self.settings.max_upload_size_bytes:
                    raise DomainValidationError("Arquivo de mídia excede o limite máximo permitido.")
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
