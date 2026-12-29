"""Integracao WhatsApp via Wuzapi (https://github.com/asternic/wuzapi) e gestao de destinatarios."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import (
    NotificationDispatchLog,
    NotificationRecipient,
    User,
    WuzapiConfig,
)
from app.exceptions import DomainValidationError, ExternalServiceError, ResourceNotFoundError
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.security import decrypt_secret, encrypt_secret
from app.services.totp_service import generate_qr_svg_data_uri

logger = logging.getLogger(__name__)

VALID_RECIPIENT_EVENTS = frozenset(
    {"sales_reservation", "exchange", "delivery_manager", "human_handoff", "courier"}
)
MAX_COURIER_RECIPIENTS = 3

EVENT_LABELS: dict[str, str] = {
    "sales_reservation": "Vendas & Reservas",
    "exchange": "Setor de Trocas",
    "delivery_manager": "Gestor (Agendamentos/Recebimento)",
    "human_handoff": "Atendimento Humano",
    "courier": "Entregador (Entrega de Venda)",
}

_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "100.100.100.200",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_BLOCKED_EXACT_IPS = frozenset(
    {
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)
_OBSCURE_INT_HOST_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|\d+)$", re.IGNORECASE)


def validate_wuzapi_url(raw_url: str) -> str:
    """Valida URL HTTP/HTTPS do Wuzapi bloqueando SSRF de metadados, IPv6 mapeado e notacoes ofuscadas."""
    cleaned = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise DomainValidationError("Informe uma URL válida para o Wuzapi (http:// ou https://).")
    if parsed.username or parsed.password:
        raise DomainValidationError("Credenciais embutidas na URL do Wuzapi não são permitidas.")

    host = parsed.hostname.strip().lower().rstrip(".")
    if host in _BLOCKED_METADATA_HOSTS or _OBSCURE_INT_HOST_RE.match(host):
        raise DomainValidationError("Endereço de destino não permitido para a URL do Wuzapi.")

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        # ::ffff:169.254.169.254 e o mesmo endereco proibido, escrito como IPv6
        mapped = getattr(ip_obj, "ipv4_mapped", None)
        effective_ip = mapped or ip_obj
        if (
            effective_ip in _BLOCKED_EXACT_IPS
            or effective_ip.is_link_local
            or effective_ip.is_multicast
            or effective_ip.is_unspecified
            or (effective_ip.is_reserved and not effective_ip.is_loopback)
        ):
            raise DomainValidationError("Endereço IP de destino não permitido para a URL do Wuzapi.")

    return cleaned


def _br_ninth_digit_candidate(phone_digits: str) -> str | None:
    """Alterna o 9o digito em celulares BR (55 + DDD + 8/9 digitos) caso a conta Wuzapi use o outro formato."""
    if not phone_digits.startswith("55"):
        return None
    if len(phone_digits) == 13 and phone_digits[4] == "9":
        return phone_digits[:4] + phone_digits[5:]
    if len(phone_digits) == 12 and phone_digits[4] in {"6", "7", "8", "9"}:
        return phone_digits[:4] + "9" + phone_digits[4:]
    return None


def normalize_whatsapp_phone(raw_phone: str) -> str:
    """So os digitos, com o 55 na frente quando faltar."""
    raw = (raw_phone or "").strip()
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    digits = re.sub(r"\D", "", raw)
    if len(digits) in {10, 11} and not digits.startswith("55"):
        digits = f"55{digits}"
    if len(digits) < 10 or len(digits) > 15:
        raise DomainValidationError(
            "Telefone WhatsApp inválido. Informe DDD + número (ex.: 11999998888 ou 5511999998888)."
        )
    return digits


class WuzapiClient:
    """Conversa com o servidor do Wuzapi."""

    def __init__(
        self,
        *,
        base_url: str,
        user_token: str,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 12.0,
    ) -> None:
        self.base_url = validate_wuzapi_url(base_url)
        self.user_token = user_token.strip()
        self._transport = transport
        self._timeout = timeout_seconds

    def _headers(self) -> dict[str, str]:
        return {
            "token": self.user_token,
            "Authorization": f"Bearer {self.user_token}",
            "Content-Type": "application/json",
        }

    def _request(
        self, method: str, path: str, json_body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(
                timeout=self._timeout,
                transport=self._transport,
                follow_redirects=False,
            ) as client:
                resp = client.request(method, url, headers=self._headers(), json=json_body)
        except httpx.HTTPError as exc:
            raise ExternalServiceError(
                f"Falha ao conectar no servidor Wuzapi ({path}): {exc}",
                details={"path": path},
            ) from exc

        try:
            payload = resp.json() if resp.content else {}
        except ValueError:
            payload = {"raw": resp.text[:300]}

        if resp.status_code >= 400:
            detail = (
                payload.get("error")
                or payload.get("message")
                or f"HTTP {resp.status_code}"
            )
            raise ExternalServiceError(
                f"Erro na API Wuzapi ({resp.status_code}): {detail}",
                details={"status_code": resp.status_code, "path": path},
            )
        return payload if isinstance(payload, dict) else {"data": payload}

    def connect_session(self) -> dict[str, Any]:
        """Conecta a sessao no servidor Wuzapi inscrevendo eventos de mensagem e QR."""
        return self._request(
            "POST",
            "/session/connect",
            json_body={
                "Subscribe": ["Message", "QR", "Connected", "LoggedOut", "PairSuccess"],
                "Immediate": False,
            },
        )

    def get_status(self) -> dict[str, Any]:
        """Consulta estado atual (`connected`, `loggedIn`, `jid`) em GET /session/status."""
        raw = self._request("GET", "/session/status")
        inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        connected = bool(inner.get("connected") or inner.get("Connected"))
        logged_in = bool(inner.get("loggedIn") or inner.get("LoggedIn"))
        jid = inner.get("jid") or inner.get("JID") or inner.get("phone")
        return {"connected": connected, "logged_in": logged_in, "jid": jid, "raw": raw}

    def get_qr(self) -> str | None:
        """QR Code pronto para a tela mostrar."""
        raw = self._request("GET", "/session/qr")
        inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        qr_val = (
            inner.get("QRCode")
            or inner.get("qrCode")
            or inner.get("qr")
            or inner.get("qrcode")
            or raw.get("QRCode")
        )
        if not qr_val or not isinstance(qr_val, str):
            return None
        cleaned = qr_val.strip()
        if cleaned.startswith("data:image/"):
            return cleaned
        # Se parecer base64 PNG/JPEG longo, retorna como PNG; senao converte texto QR para SVG
        if cleaned.startswith("iVBORw0KGgo") or (len(cleaned) > 400 and " " not in cleaned):
            return f"data:image/png;base64,{cleaned}"
        return generate_qr_svg_data_uri(cleaned, scale=5)

    def disconnect_session(self) -> dict[str, Any]:
        """Encerra a sessao conectada no Wuzapi."""
        return self._request("POST", "/session/logout")

    def set_webhook(
        self, *, webhook_url: str, events: list[str] | None = None
    ) -> dict[str, Any]:
        """Configura o webhook no Wuzapi via POST /webhook."""
        event_list = events or ["Message", "QR", "Connected", "LoggedOut", "PairSuccess"]
        return self._request(
            "POST",
            "/webhook",
            json_body={"webhookurl": webhook_url, "events": event_list},
        )

    def set_signing_key(self, key: str) -> dict[str, Any]:
        """Com a chave cadastrada, o Wuzapi assina cada aviso no cabecalho `x-hmac-signature`."""
        return self._request("POST", "/session/hmac/config", json_body={"hmac_key": key})

    def download_media(self, kind: str, file: dict[str, Any]) -> bytes:
        """Baixa a foto (`image`) ou o audio (`audio`) que o cliente mandou, ja decifrado."""
        raw = self._request("POST", f"/chat/download{kind}", json_body=file)
        inner = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        # Vem como `data:tipo;base64,...`
        return base64.b64decode(str(inner.get("Data") or "").rpartition(",")[2], validate=True)

    def send_typing(self, *, phone: str, active: bool) -> dict[str, Any]:
        """Mostra ou tira o "digitando..." na conversa do cliente."""
        state = "composing" if active else "paused"
        return self._request("POST", "/chat/presence", json_body={"Phone": phone, "State": state, "Media": ""})

    def send_text_message(self, *, phone: str, body: str) -> dict[str, Any]:
        """Envia mensagem de texto WhatsApp via POST /chat/send/text."""
        return self._send("/chat/send/text", phone, {"Body": body})

    def send_link_button(self, *, phone: str, body: str, label: str, url: str) -> dict[str, Any]:
        """Texto com um botao que abre o endereco."""
        button = {"type": "cta_url", "title": label, "url": url}
        return self._send("/chat/send/buttons", phone, {"Body": body, "Buttons": [button]})

    def _send(self, path: str, phone: str, content: dict[str, Any]) -> dict[str, Any]:
        """Envia e, se o numero nao existir, tenta a outra forma do celular BR (com ou sem o 9)."""
        normalized_phone = normalize_whatsapp_phone(phone)

        def _post_send(target_phone: str) -> dict[str, Any]:
            payload = self._request("POST", path, json_body={"Phone": target_phone, **content})
            if isinstance(payload, dict) and (
                payload.get("success") is False
                or (isinstance(payload.get("code"), int) and payload["code"] >= 400)
            ):
                detail = payload.get("error") or payload.get("message") or "Falha retornada pelo Wuzapi"
                raise ExternalServiceError(
                    f"Erro na API Wuzapi ao enviar mensagem: {detail}",
                    details={"path": path},
                )
            return payload

        try:
            return _post_send(normalized_phone)
        except ExternalServiceError as exc:
            err_low = str(exc).lower()
            alt_phone = _br_ninth_digit_candidate(normalized_phone)
            jid_hints = ("jid", "not registered", "does not exist", "no whatsapp", "not on whatsapp", "not found", "no lid", "invalid")
            if alt_phone and any(hint in err_low for hint in jid_hints):
                return _post_send(alt_phone)
            raise


_AI_REPLIES_KEY = "whatsapp_ai_replies"


def ai_replies_enabled(db: Session) -> bool:
    """A IA responde quem escreve no WhatsApp conectado por QR Code?"""
    return bool(get_panel_setting(db, _AI_REPLIES_KEY, {"enabled": True})["enabled"])


def set_ai_replies(db: Session, *, enabled: bool, actor: User | None) -> None:
    set_panel_setting(db, _AI_REPLIES_KEY, {"enabled": enabled}, actor=actor)
    record_audit_log(
        db,
        action="wuzapi.ai_replies_changed",
        entity_type="installation",
        actor_user=actor,
        after_data={"enabled": enabled},
    )
    db.commit()


def _get_or_init_config_from_env(db: Session, settings: Settings) -> WuzapiConfig | None:
    cfg = db.scalar(select(WuzapiConfig).order_by(WuzapiConfig.id.asc()))
    if cfg is not None:
        return cfg

    env_url = (settings.wuzapi_base_url or "").strip()
    env_token = (
        settings.wuzapi_user_token.get_secret_value().strip()
        if settings.wuzapi_user_token
        else ""
    )
    if env_url and env_token:
        env_secret = (
            settings.wuzapi_webhook_secret.get_secret_value().strip()
            if settings.wuzapi_webhook_secret
            else ""
        )
        cfg = WuzapiConfig(
            base_url=validate_wuzapi_url(env_url),
            user_token_enc=encrypt_secret(env_token, settings),
            webhook_secret_enc=encrypt_secret(env_secret, settings) if env_secret else None,
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
        return cfg
    return None


def build_wuzapi_client_from_db(
    db: Session,
    settings: Settings | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[WuzapiClient | None, WuzapiConfig | None]:
    """Monta cliente Wuzapi a partir da configuracao criptografada no banco ou .env."""
    resolved = settings or get_settings()
    cfg = _get_or_init_config_from_env(db, resolved)
    if cfg is None:
        return None, None
    token = decrypt_secret(cfg.user_token_enc, resolved)
    if not cfg.base_url or not token:
        return None, cfg
    return WuzapiClient(base_url=cfg.base_url, user_token=token, transport=transport), cfg


def save_wuzapi_config(
    db: Session,
    settings: Settings,
    *,
    base_url: str,
    user_token: str | None = None,
    webhook_secret: str | None = None,
) -> WuzapiConfig:
    """Salva URL e tokens do Wuzapi criptografados no banco."""
    cleaned_url = validate_wuzapi_url(base_url)
    cfg = db.scalar(select(WuzapiConfig).order_by(WuzapiConfig.id.asc()))

    if cfg is None:
        if not user_token or not user_token.strip():
            raise DomainValidationError("Informe o User Token do Wuzapi para salvar a integração.")
        cfg = WuzapiConfig(
            base_url=cleaned_url,
            user_token_enc=encrypt_secret(user_token.strip(), settings),
            webhook_secret_enc=(
                encrypt_secret(webhook_secret.strip(), settings)
                if webhook_secret and webhook_secret.strip()
                else None
            ),
        )
        db.add(cfg)
    else:
        cfg.base_url = cleaned_url
        if user_token and user_token.strip():
            cfg.user_token_enc = encrypt_secret(user_token.strip(), settings)
        if webhook_secret is not None:
            cfg.webhook_secret_enc = (
                encrypt_secret(webhook_secret.strip(), settings)
                if webhook_secret.strip()
                else None
            )
    cfg.last_error = None
    db.commit()
    db.refresh(cfg)
    return cfg


def create_wuzapi_user_via_admin(
    *,
    base_url: str,
    admin_token: str,
    name: str,
    user_token: str,
    webhook_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Cria instancia/usuario no Wuzapi usando POST /admin/users com WUZAPI_ADMIN_TOKEN."""
    cleaned_url = validate_wuzapi_url(base_url)
    cleaned_admin = (admin_token or "").strip()
    if not cleaned_admin:
        raise DomainValidationError("Informe o Admin Token do Wuzapi para criar a instância automaticamente.")

    payload: dict[str, Any] = {
        "name": name.strip() or "alphatrix-loja",
        "token": user_token.strip(),
        "events": "Message,QR,Connected,LoggedOut,PairSuccess",
    }
    if webhook_url:
        payload["webhook"] = webhook_url

    headers = {
        "Authorization": cleaned_admin,
        "Content-Type": "application/json",
    }
    try:
        with httpx.Client(timeout=12.0, transport=transport, follow_redirects=False) as client:
            resp = client.post(f"{cleaned_url}/admin/users", headers=headers, json=payload)
        data = resp.json() if resp.content else {}
    except httpx.HTTPError as exc:
        raise ExternalServiceError(
            f"Não foi possível conectar no servidor Wuzapi em {cleaned_url}: {exc}"
        ) from exc

    if resp.status_code >= 400:
        msg = str((data.get("error") if isinstance(data, dict) else "") or data or resp.status_code)
        # 409: este token ja existe la, e tudo bem
        if (
            resp.status_code != 409
            and "exist" not in msg.lower()
            and "duplicate" not in msg.lower()
            and "unique" not in msg.lower()
        ):
            raise ExternalServiceError(f"Erro ao criar usuário no Wuzapi ({resp.status_code}): {msg}")
    return data if isinstance(data, dict) else {"data": data}


def _signing_key(secret: str) -> str:
    # O Wuzapi exige 32 caracteres ou mais, e o segredo digitado no painel pode ser menor
    return hashlib.sha256(f"wuzapi-webhook:{secret}".encode()).hexdigest()


def _webhook_secret(cfg: WuzapiConfig | None, settings: Settings) -> str:
    secret = decrypt_secret(cfg.webhook_secret_enc, settings) if cfg is not None and cfg.webhook_secret_enc else ""
    if not secret and settings.wuzapi_webhook_secret:
        secret = settings.wuzapi_webhook_secret.get_secret_value().strip()
    return secret


def _register_signing_key(client: WuzapiClient, cfg: WuzapiConfig, settings: Settings) -> None:
    if secret := _webhook_secret(cfg, settings):
        client.set_signing_key(_signing_key(secret))


def keep_signing_key(db: Session, settings: Settings, *, transport: httpx.BaseTransport | None = None) -> bool:
    """Repete o cadastro da chave: conexoes antigas nao a tem, e o Wuzapi pode perde-la ao reiniciar."""
    client, cfg = build_wuzapi_client_from_db(db, settings, transport=transport)
    if client is None or cfg is None or not cfg.phone_jid:
        return True
    # Solta o banco antes de esperar o Wuzapi
    db.commit()
    try:
        _register_signing_key(client, cfg, settings)
        return True
    except ExternalServiceError as exc:
        logger.warning("Aviso ao registrar webhook no Wuzapi, chave de assinatura nao cadastrada: %s", exc)
        return False


def _configure_webhook_if_possible(
    client: WuzapiClient,
    cfg: WuzapiConfig,
    settings: Settings,
    *,
    webhook_base_url: str | None,
) -> None:
    if not webhook_base_url:
        return
    base = webhook_base_url.strip().rstrip("/")
    target = f"{base}/api/v1/webhooks/wuzapi"
    try:
        client.set_webhook(webhook_url=target)
        _register_signing_key(client, cfg, settings)
    except Exception as exc:
        logger.warning("Aviso ao registrar webhook automaticamente no Wuzapi: %s", exc)


def _maybe_autostart_local_wuzapi(
    target_url: str,
    settings: Settings,
    transport: httpx.BaseTransport | None,
) -> dict[str, str] | None:
    """Auto-inicia (e compila via Go ou usa Docker) o Wuzapi local em 127.0.0.1:8080 apos git clone."""
    if transport is not None or settings.app_env != "development":
        return None
    parsed = urlparse(target_url)
    if (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost"}:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if port != 8080:
        return None

    try:
        from scripts.run_wuzapi import ensure_local_wuzapi_running
    except Exception as exc:
        logger.warning("Nao foi possivel carregar auto-bootstrap do Wuzapi: %s", exc)
        return None

    boot = ensure_local_wuzapi_running(port=port, wait_seconds=8.0)
    cfg_tokens = boot.get("config") if isinstance(boot.get("config"), dict) else None
    if not boot.get("running"):
        raise ExternalServiceError(
            "Não foi possível iniciar o servidor local Wuzapi (porta 8080). "
            "Verifique sua conexão com a internet para o download inicial automático ou abra o Docker Desktop "
            "e reinicie com .venv/bin/python scripts/start_server.py.",
            details={"port": port, "mode": boot.get("mode")},
        )
    return cfg_tokens


def _connect_session(
    client: Any,
    cfg: WuzapiConfig,
    settings: Settings,
    *,
    local_tokens: dict[str, str] | None,
    webhook_base_url: str | None,
    transport: httpx.BaseTransport | None,
) -> None:
    """Conecta. Se o Wuzapi local nasceu limpo (git clone ou reset), recria o usuario e tenta de novo."""
    try:
        client.connect_session()
        return
    except ExternalServiceError as exc:
        admin_token = (local_tokens or {}).get("WUZAPI_ADMIN_TOKEN") or (
            settings.wuzapi_admin_token.get_secret_value().strip() if settings.wuzapi_admin_token else ""
        )
        unknown_user = "401" in str(exc) or "403" in str(exc)
        if local_tokens is None or not admin_token or not unknown_user:
            raise
    create_wuzapi_user_via_admin(
        base_url=cfg.base_url,
        admin_token=admin_token,
        name="alphatrix-loja",
        user_token=client.user_token,
        webhook_url=(
            f"{webhook_base_url.strip().rstrip('/')}/api/v1/webhooks/wuzapi" if webhook_base_url else None
        ),
        transport=transport,
    )
    _configure_webhook_if_possible(client, cfg, settings, webhook_base_url=webhook_base_url)
    client.connect_session()


def _apply_session_status(client: Any, cfg: WuzapiConfig) -> None:
    status = client.get_status()
    cfg.connected = status["connected"]
    cfg.logged_in = status["logged_in"]
    if status.get("jid"):
        cfg.phone_jid = str(status["jid"])


def _wait_for_qr(client: Any, *, attempts: int) -> str | None:
    """O QR demora um instante para nascer depois da conexao."""
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.5)
        try:
            if qr_uri := client.get_qr():
                return qr_uri
        except Exception:
            continue
    return None


def connect_and_fetch_qr(
    db: Session,
    settings: Settings,
    *,
    webhook_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Inicia conexao com o servidor Wuzapi, configura webhook e busca status ou QR Code."""
    client, cfg = build_wuzapi_client_from_db(db, settings, transport=transport)
    if client is None or cfg is None:
        # Em ambiente local recem-clonado sem config no banco, provisiona tudo em 1 clique
        if transport is None and settings.app_env == "development":
            return provision_wuzapi_instance(
                db, settings, webhook_base_url=webhook_base_url, transport=transport
            )
        raise DomainValidationError("Configure a URL e o User Token do Wuzapi antes de conectar.")

    local_tokens = _maybe_autostart_local_wuzapi(cfg.base_url, settings, transport)
    try:
        _configure_webhook_if_possible(client, cfg, settings, webhook_base_url=webhook_base_url)
        _connect_session(
            client,
            cfg,
            settings,
            local_tokens=local_tokens,
            webhook_base_url=webhook_base_url,
            transport=transport,
        )
        _apply_session_status(client, cfg)
        cfg.last_checked_at = utc_now()
        cfg.last_error = None
        if cfg.logged_in:
            cfg.last_qr_data_uri = None
        else:
            qr_uri = _wait_for_qr(client, attempts=1 if transport is not None else 5)
            if qr_uri:
                cfg.last_qr_data_uri = qr_uri
            _apply_session_status(client, cfg)
        db.commit()
        db.refresh(cfg)
    except Exception as exc:
        cfg.last_error = str(exc)[:300]
        cfg.last_checked_at = utc_now()
        db.commit()
        raise
    return serialize_wuzapi_status(cfg, settings)


def provision_wuzapi_instance(
    db: Session,
    settings: Settings,
    *,
    base_url: str | None = None,
    admin_token: str | None = None,
    user_token: str | None = None,
    webhook_secret: str | None = None,
    webhook_base_url: str | None = None,
    instance_name: str = "alphatrix-loja",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Prepara o WhatsApp sem configurar nada a mao: chaves, usuario, endereco de aviso e QR Code.

    Cada dado vem do que foi digitado, senao do que ja estava salvo, senao do .env, senao e criado.
    """
    existing = _get_or_init_config_from_env(db, settings)
    resolved_url = validate_wuzapi_url(
        (base_url or "").strip()
        or (existing.base_url if existing else "")
        or (settings.wuzapi_base_url or "").strip()
        or "http://127.0.0.1:8080"
    )

    existing_token = decrypt_secret(existing.user_token_enc, settings) if existing else ""
    env_user_token = (
        settings.wuzapi_user_token.get_secret_value().strip()
        if settings.wuzapi_user_token
        else ""
    )
    resolved_user_token = (user_token or "").strip() or existing_token or env_user_token or f"ax_{secrets.token_hex(16)}"

    existing_secret = decrypt_secret(existing.webhook_secret_enc, settings) if existing else ""
    env_webhook_secret = (
        settings.wuzapi_webhook_secret.get_secret_value().strip()
        if settings.wuzapi_webhook_secret
        else ""
    )
    resolved_secret = (
        (webhook_secret or "").strip()
        or existing_secret
        or env_webhook_secret
        or f"whk_{secrets.token_hex(16)}"
    )

    local_tokens = _maybe_autostart_local_wuzapi(resolved_url, settings, transport)

    resolved_admin_token = (
        (admin_token or "").strip()
        or (
            settings.wuzapi_admin_token.get_secret_value().strip()
            if settings.wuzapi_admin_token
            else ""
        )
        or ((local_tokens or {}).get("WUZAPI_ADMIN_TOKEN") or "").strip()
    )
    hook_target = (
        f"{webhook_base_url.strip().rstrip('/')}/api/v1/webhooks/wuzapi"
        if webhook_base_url
        else None
    )

    if resolved_admin_token:
        create_wuzapi_user_via_admin(
            base_url=resolved_url,
            admin_token=resolved_admin_token,
            name=instance_name,
            user_token=resolved_user_token,
            webhook_url=hook_target,
            transport=transport,
        )

    save_wuzapi_config(
        db,
        settings,
        base_url=resolved_url,
        user_token=resolved_user_token,
        webhook_secret=resolved_secret,
    )
    return connect_and_fetch_qr(
        db,
        settings,
        webhook_base_url=webhook_base_url,
        transport=transport,
    )


def refresh_wuzapi_session_status(
    db: Session,
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Atualiza status conectado/pareado e QR se disponivel."""
    client, cfg = build_wuzapi_client_from_db(db, settings, transport=transport)
    if client is None or cfg is None:
        return serialize_wuzapi_status(None, settings)

    try:
        st = client.get_status()
        cfg.connected = st["connected"]
        cfg.logged_in = st["logged_in"]
        if st.get("jid"):
            cfg.phone_jid = str(st["jid"])
        cfg.last_checked_at = utc_now()
        cfg.last_error = None
        if cfg.connected and not cfg.logged_in:
            qr_uri = client.get_qr()
            if qr_uri:
                cfg.last_qr_data_uri = qr_uri
        elif cfg.logged_in:
            cfg.last_qr_data_uri = None
        db.commit()
        db.refresh(cfg)
    except Exception as exc:
        cfg.last_error = str(exc)[:300]
        cfg.last_checked_at = utc_now()
        db.commit()
    return serialize_wuzapi_status(cfg, settings)


def sync_wuzapi_session_before_send(
    db: Session,
    client: WuzapiClient,
    cfg: WuzapiConfig | None,
) -> bool:
    """Consulta o status atual no Wuzapi e tenta reconectar sessao ja pareada antes do envio."""
    try:
        st = client.get_status()
        if not st.get("connected") and cfg is not None and cfg.phone_jid:
            try:
                client.connect_session()
                st = client.get_status()
            except Exception as conn_exc:
                logger.debug("Falha ao tentar reconectar sessao Wuzapi: %s", conn_exc)
        if cfg is not None:
            cfg.connected = bool(st.get("connected"))
            cfg.logged_in = bool(st.get("logged_in"))
            if st.get("jid"):
                cfg.phone_jid = str(st["jid"])
            cfg.last_checked_at = utc_now()
            if cfg.logged_in:
                cfg.last_error = None
            db.flush()
        return bool(st.get("logged_in"))
    except Exception as exc:
        logger.debug("Nao foi possivel sincronizar sessao Wuzapi antes do envio: %s", exc)
        return False


def disconnect_wuzapi_session(
    db: Session,
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Desconecta a sessao do WhatsApp no servidor Wuzapi."""
    client, cfg = build_wuzapi_client_from_db(db, settings, transport=transport)
    if client is None or cfg is None:
        return serialize_wuzapi_status(None, settings)

    try:
        client.disconnect_session()
    except Exception as exc:
        logger.warning("Wuzapi disconnect fallback cleanup: %s", exc)
    cfg.connected = False
    cfg.logged_in = False
    cfg.last_qr_data_uri = None
    cfg.last_checked_at = utc_now()
    db.commit()
    db.refresh(cfg)
    return serialize_wuzapi_status(cfg, settings)


def serialize_wuzapi_status(cfg: WuzapiConfig | None, settings: Settings) -> dict[str, Any]:
    """Serializa estado Wuzapi mascarando segredos (nunca retorna tokens em claro)."""
    has_admin = bool(
        settings.wuzapi_admin_token and settings.wuzapi_admin_token.get_secret_value().strip()
    )
    if cfg is None:
        return {
            "configured": False,
            "base_url": (settings.wuzapi_base_url or "http://127.0.0.1:8080").strip(),
            "has_admin_token": has_admin,
            "has_user_token": False,
            "user_token_masked": "",
            "has_webhook_secret": False,
            "connected": False,
            "logged_in": False,
            "phone_jid": None,
            "qr_data_uri": None,
            "last_checked_at": None,
            "last_error": None,
        }
    token = decrypt_secret(cfg.user_token_enc, settings)
    secret = decrypt_secret(cfg.webhook_secret_enc, settings)
    masked = f"••••{token[-4:]}" if len(token) >= 4 else ("••••" if token else "")
    return {
        "configured": bool(cfg.base_url and token),
        "base_url": cfg.base_url,
        "has_admin_token": has_admin,
        "has_user_token": bool(token),
        "user_token_masked": masked,
        "has_webhook_secret": bool(secret),
        "connected": bool(cfg.connected),
        "logged_in": bool(cfg.logged_in),
        "phone_jid": cfg.phone_jid,
        "qr_data_uri": cfg.last_qr_data_uri,
        "last_checked_at": cfg.last_checked_at.isoformat() if cfg.last_checked_at else None,
        "last_error": cfg.last_error,
    }


def verify_wuzapi_webhook_token(
    db: Session, settings: Settings, provided_token: str | None, *, signature: str = "", body: bytes = b""
) -> bool:
    """Aceita a assinatura do Wuzapi sobre o corpo inteiro, ou o segredo no cabecalho. Em tempo constante."""
    expected = _webhook_secret(_get_or_init_config_from_env(db, settings), settings)
    if not expected:
        return False
    if signature:
        right = hmac.new(_signing_key(expected).encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(right.encode(), signature.strip().lower().encode("utf-8"))
    if not provided_token:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided_token.strip().encode("utf-8"))


def list_recipients(db: Session) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(NotificationRecipient).order_by(
            NotificationRecipient.event_type.asc(), NotificationRecipient.id.asc()
        )
    ).all()
    return [
        {
            "id": r.id,
            "event_type": r.event_type,
            "event_label": EVENT_LABELS.get(r.event_type, r.event_type),
            "recipient_name": r.recipient_name,
            "whatsapp_phone": r.whatsapp_phone,
            "is_active": r.is_active,
        }
        for r in rows
    ]


def add_recipient(
    db: Session, *, event_type: str, recipient_name: str, whatsapp_phone: str
) -> dict[str, Any]:
    norm_event = (event_type or "").strip().lower()
    if norm_event not in VALID_RECIPIENT_EVENTS:
        raise DomainValidationError(
            "Tipo de evento inválido para destinatário WhatsApp.",
            details={"valid_events": sorted(VALID_RECIPIENT_EVENTS)},
        )
    cleaned_name = (recipient_name or "").strip()
    if len(cleaned_name) < 2:
        raise DomainValidationError("Informe o nome do responsável.")
    norm_phone = normalize_whatsapp_phone(whatsapp_phone)

    existing = db.scalar(
        select(NotificationRecipient).where(
            NotificationRecipient.event_type == norm_event,
            NotificationRecipient.whatsapp_phone == norm_phone,
        )
    )
    if existing is not None:
        existing.recipient_name = cleaned_name
        existing.is_active = True
        db.commit()
        db.refresh(existing)
        target = existing
    else:
        if norm_event == "courier":
            current_couriers = db.scalars(
                select(NotificationRecipient.id).where(NotificationRecipient.event_type == "courier")
            ).all()
            if len(current_couriers) >= MAX_COURIER_RECIPIENTS:
                raise DomainValidationError(
                    f"Limite máximo de {MAX_COURIER_RECIPIENTS} entregadores cadastrados atingido. "
                    "Remova ou edite um entregador existente para adicionar outro."
                )
        target = NotificationRecipient(
            event_type=norm_event,
            recipient_name=cleaned_name,
            whatsapp_phone=norm_phone,
            is_active=True,
        )
        db.add(target)
        db.commit()
        db.refresh(target)

    return {
        "id": target.id,
        "event_type": target.event_type,
        "event_label": EVENT_LABELS.get(target.event_type, target.event_type),
        "recipient_name": target.recipient_name,
        "whatsapp_phone": target.whatsapp_phone,
        "is_active": target.is_active,
    }


def toggle_recipient(db: Session, recipient_id: int) -> dict[str, Any]:
    row = db.get(NotificationRecipient, recipient_id)
    if row is None:
        raise ResourceNotFoundError("Contato não encontrado.")
    row.is_active = not row.is_active
    db.commit()
    db.refresh(row)
    return {
        "id": row.id,
        "event_type": row.event_type,
        "event_label": EVENT_LABELS.get(row.event_type, row.event_type),
        "recipient_name": row.recipient_name,
        "whatsapp_phone": row.whatsapp_phone,
        "is_active": row.is_active,
    }


def delete_recipient(db: Session, recipient_id: int) -> None:
    row = db.get(NotificationRecipient, recipient_id)
    if row is None:
        raise ResourceNotFoundError("Contato não encontrado.")
    db.delete(row)
    db.commit()


def list_dispatch_logs(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(NotificationDispatchLog)
        .order_by(NotificationDispatchLog.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": r.id,
            "event_type": r.event_type,
            "department": r.department,
            "reference_code": r.reference_code,
            "recipient_name": r.recipient_name,
            "recipient_phone": r.recipient_phone,
            "message": r.message,
            "provider": r.provider,
            "status": r.status,
            "error_message": r.error_message,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
