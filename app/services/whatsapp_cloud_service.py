"""API oficial do WhatsApp (Meta Cloud API) configurada pelo painel, e a escolha do canal dos avisos.

As respostas saem sempre pelo canal em que o cliente escreveu. Aviso que a loja inicia (pedido, equipe,
lembrete) sai por um canal so: o escolhido no painel ou, se ele estiver fora, o outro.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.core.channels.base import is_whatsapp_user_id
from app.core.channels.whatsapp_cloud import MetaWhatsAppCloudAdapter
from app.database.base import utc_now
from app.database.models import AppSetting, Conversation, Message, User
from app.exceptions import DomainValidationError, ExternalServiceError
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.security import decrypt_secret, encrypt_secret
from app.services.store_config_service import get_store_settings_snapshot
from app.services.wuzapi_service import (
    _br_ninth_digit_candidate,
    build_wuzapi_client_from_db,
    normalize_whatsapp_phone,
)

SETTING_KEY = "whatsapp_cloud"
WEBHOOK_PATH = "/api/v1/webhooks/meta-whatsapp"
_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "phone_number_id": "",
    "waba_id": "",
    "display_phone": "",
    "verified_name": "",
    "token_last4": "",
    "subscribed": False,
    "notices_channel": "",
    "template_name": "",
    "template_language": "pt_BR",
}
# A Meta libera texto livre por 24 h depois da ultima mensagem do cliente; a folga evita a virada
_SERVICE_WINDOW = timedelta(hours=23, minutes=50)
_WINDOW_CLOSED_CODE = 131047
_TEMPLATE_TEXT_LIMIT = 900
SUGGESTED_TEMPLATE = "Aviso da {{1}}: {{2}} Se tiver dúvida, responda esta mensagem."


# Configuracao


def _load(db: Session, settings: Settings) -> tuple[dict[str, Any], dict[str, str]]:
    values = get_panel_setting(db, SETTING_KEY, _DEFAULTS)
    row = db.get(AppSetting, SETTING_KEY)
    raw = decrypt_secret(row.secret_enc, settings) if row is not None and row.secret_enc else None
    return values, json.loads(raw) if raw else {}


def cloud_settings(db: Session, settings: Settings) -> Settings:
    """Settings com a conta salva no painel; sem nada salvo, valem as variaveis do servidor.

    Le o banco a cada uso, para todos os processos enxergarem na hora uma troca feita no painel.
    """
    values, hidden = _load(db, settings)
    updates: dict[str, Any] = {}
    if hidden:
        updates = {
            "meta_whatsapp_token": SecretStr(hidden["token"]) if values["enabled"] else None,
            "meta_whatsapp_phone_number_id": values["phone_number_id"],
            "meta_whatsapp_app_secret": SecretStr(hidden["app_secret"]),
            "meta_whatsapp_verify_token": SecretStr(hidden["verify_token"]),
        }
    return settings.model_copy(update=updates) if updates else settings


def _is_ready(settings: Settings) -> bool:
    return bool(settings.meta_whatsapp_token and settings.meta_whatsapp_phone_number_id)


def is_cloud_connected(db: Session, settings: Settings) -> bool:
    return _is_ready(cloud_settings(db, settings))


def _notices_channel(values: dict[str, Any], settings: Settings) -> str:
    return values["notices_channel"] or (
        "meta" if settings.whatsapp_provider == "meta_cloud" else "wuzapi"
    )


def cloud_status(db: Session, settings: Settings, *, base_url: str) -> dict[str, Any]:
    values, hidden = _load(db, settings)
    from_env = not hidden and _is_ready(settings)
    return {
        **{k: values[k] for k in _DEFAULTS if k != "token_last4"},
        "configured": bool(hidden) or from_env,
        "enabled": values["enabled"] if hidden else from_env,
        "source": "panel" if hidden else ("env" if from_env else None),
        "token_masked": f"••••{values['token_last4']}" if hidden else None,
        "notices_channel": _notices_channel(values, settings),
        "webhook_url": f"{base_url.rstrip('/')}{WEBHOOK_PATH}",
        # So serve para o cadastro do endereco na Meta; quem assina as mensagens e o App Secret
        "verify_token": hidden.get("verify_token"),
        "suggested_template": SUGGESTED_TEMPLATE,
    }


def _graph(
    method: str,
    path: str,
    *,
    settings: Settings,
    token: str,
    params: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    url = f"https://graph.facebook.com/{settings.meta_graph_api_version}/{path}"
    try:
        with httpx.Client(timeout=12.0, transport=transport) as client:
            response = client.request(
                method, url, params=params, headers={"Authorization": f"Bearer {token}"}
            )
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ExternalServiceError("Não foi possível falar com a Meta agora. Tente de novo.") from exc
    if response.status_code >= 500:
        raise ExternalServiceError("A Meta está fora do ar neste momento. Tente de novo mais tarde.")
    if response.status_code >= 400:
        code = (data.get("error") or {}).get("code") if isinstance(data, dict) else None
        raise DomainValidationError(
            "A Meta recusou os dados. Confira o token, o App Secret, os números de identificação e as "
            f"permissões do token (código {code or response.status_code})."
        )
    return data if isinstance(data, dict) else {}


def connect_cloud(
    db: Session,
    settings: Settings,
    *,
    token: str,
    app_secret: str,
    phone_number_id: str,
    waba_id: str,
    actor: User,
    audit: dict[str, Any],
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Confere os dados com a Meta e salva cifrado. Quem chama ja validou o 2FA."""
    # Com esta prova a Meta tambem confere se o App Secret e do mesmo aplicativo do token
    proof = hmac.new(app_secret.encode(), token.encode(), hashlib.sha256).hexdigest()
    found = _graph(
        "GET",
        f"{waba_id}/phone_numbers",
        settings=settings,
        token=token,
        params={"fields": "id,display_phone_number,verified_name", "limit": "100", "appsecret_proof": proof},
        transport=transport,
    )
    phone = next((p for p in found.get("data") or [] if str(p.get("id")) == phone_number_id), None)
    if phone is None:
        raise DomainValidationError("Este número não pertence à conta do WhatsApp informada.")

    before, hidden = _load(db, settings)
    secret = {
        "token": token,
        "app_secret": app_secret,
        "verify_token": hidden.get("verify_token") or secrets.token_urlsafe(32),
    }
    row = set_panel_setting(
        db,
        SETTING_KEY,
        {
            "enabled": True,
            "phone_number_id": phone_number_id,
            "waba_id": waba_id,
            "display_phone": str(phone.get("display_phone_number") or ""),
            "verified_name": str(phone.get("verified_name") or ""),
            "token_last4": token[-4:],
            "subscribed": False,
        },
        actor=actor,
    )
    row.secret_enc = encrypt_secret(json.dumps(secret), settings)
    record_audit_log(
        db,
        action="whatsapp_cloud.connected",
        entity_type="app_setting",
        entity_id=SETTING_KEY,
        actor_user=actor,
        actor_channel="admin_web",
        before_data={"phone_number_id": before["phone_number_id"], "enabled": before["enabled"]},
        after_data={"phone_number_id": phone_number_id, "waba_id": waba_id},
        **audit,
    )
    db.commit()

    # Sem esta inscricao a Meta nao entrega as mensagens; se falhar, basta salvar de novo
    try:
        _graph(
            "POST",
            f"{waba_id}/subscribed_apps",
            settings=settings,
            token=token,
            params={"appsecret_proof": proof},
            transport=transport,
        )
    except (DomainValidationError, ExternalServiceError):
        return
    set_panel_setting(db, SETTING_KEY, {"subscribed": True}, actor=actor)
    db.commit()


def update_cloud_options(
    db: Session, settings: Settings, values: dict[str, Any], *, actor: User, audit: dict[str, Any]
) -> None:
    """Liga, desliga ou muda as opcoes de aviso, sem tocar nas credenciais."""
    before, hidden = _load(db, settings)
    if values.get("enabled") and not hidden:
        raise DomainValidationError("Conecte a conta da Meta antes de ligar.")
    set_panel_setting(db, SETTING_KEY, values, actor=actor)
    record_audit_log(
        db,
        action="whatsapp_cloud.options_saved",
        entity_type="app_setting",
        entity_id=SETTING_KEY,
        actor_user=actor,
        actor_channel="admin_web",
        before_data={k: before[k] for k in values},
        after_data=values,
        **audit,
    )
    db.commit()


# Envio


@dataclass
class ChannelState:
    """Situacao do canal no formato que os avisos ja usam para o Wuzapi."""

    connected: bool = True
    logged_in: bool = True
    phone_jid: str | None = None


def _one_line(text: str) -> str:
    """Parametro de modelo em uma linha so, com ponto no fim de cada trecho."""
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    joined = " ".join(
        line if line[-1] in ".!?:;," or "://" in line.split(" ")[-1] else f"{line}." for line in lines
    )
    return joined if len(joined) <= _TEMPLATE_TEXT_LIMIT else f"{joined[: _TEMPLATE_TEXT_LIMIT - 3]}..."


class CloudSender:
    """Envia pela API oficial: texto livre dentro das 24 h e modelo aprovado fora delas."""

    provider = "meta_whatsapp"

    def __init__(
        self,
        db: Session,
        settings: Settings,
        *,
        template_name: str,
        template_language: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.db = db
        self.adapter = MetaWhatsAppCloudAdapter(settings=settings, transport=transport)
        self.template_name = template_name
        self.template_language = template_language

    def _window_is_open(self, recipient: str) -> bool:
        numbers = {recipient, _br_ninth_digit_candidate(recipient) or recipient}
        return (
            self.db.scalar(
                select(Message.id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.session_id.in_([meta_session_id(n) for n in numbers]),
                    Message.sender == "user",
                    Message.created_at >= utc_now() - _SERVICE_WINDOW,
                )
                .limit(1)
            )
            is not None
        )

    def send_link_button(self, *, phone: str, body: str, label: str, url: str) -> dict[str, Any] | None:
        """None fora das 24 h: ai so sai o modelo aprovado, que leva o link no texto."""
        recipient = phone if is_whatsapp_user_id(phone) else normalize_whatsapp_phone(phone)
        if not self._window_is_open(recipient):
            return None
        return self._result(self.adapter.send_link_button(to_recipient=recipient, body=body, label=label, url=url))

    def send_text_message(self, *, phone: str, body: str) -> dict[str, Any]:
        recipient = phone if is_whatsapp_user_id(phone) else normalize_whatsapp_phone(phone)
        if self._window_is_open(recipient):
            try:
                return self._result(self.adapter.send_text_message(to_recipient=recipient, body=body))
            except ExternalServiceError as exc:
                error = ((exc.details or {}).get("body") or {}).get("error") or {}
                if error.get("code") != _WINDOW_CLOSED_CODE:
                    raise
        if not self.template_name:
            raise DomainValidationError(
                "A Meta só aceita texto livre até 24 h depois da última mensagem da pessoa. "
                "Cadastre o modelo aprovado em Integrações para enviar este aviso."
            )
        # O modelo ja comeca com o nome da loja; o cabecalho dos avisos sairia repetido
        store = str(get_store_settings_snapshot(self.db).get("store_name") or "").strip() or "loja"
        header, _, rest = body.partition("\n")
        text = rest if rest and header.strip().upper() == store.upper() else body
        return self._result(
            self.adapter.send_template_message(
                to_recipient=recipient,
                name=self.template_name,
                language=self.template_language,
                parameters=[" ".join(store.split())[:60], _one_line(text)],
            )
        )

    @staticmethod
    def _result(response: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"Id": response.get("external_id")}}


def meta_session_id(sender: str) -> str:
    """Conversa da API oficial, por telefone ou pelo ID que a Meta envia quando nao ha telefone."""
    if is_whatsapp_user_id(sender):
        # O ID tem ponto e pode ser longo; o identificador da conversa nao aceita nenhum dos dois
        sender = hashlib.sha256(sender.encode()).hexdigest()
    return f"meta_{sender}"


def build_cloud_sender(
    db: Session, settings: Settings, *, transport: httpx.BaseTransport | None = None
) -> CloudSender:
    values, _hidden = _load(db, settings)
    return CloudSender(
        db,
        cloud_settings(db, settings),
        template_name=values["template_name"],
        template_language=values["template_language"],
        transport=transport,
    )


def build_whatsapp_sender(
    db: Session,
    settings: Settings | None = None,
    *,
    transport: httpx.BaseTransport | None = None,
    allow_cloud: bool = True,
) -> tuple[Any, Any]:
    """Canal dos avisos, no mesmo formato de `build_wuzapi_client_from_db`: (cliente, situacao)."""
    resolved = settings or get_settings()
    wuzapi, cfg = build_wuzapi_client_from_db(db, resolved, transport=transport)
    cloud = cloud_settings(db, resolved)
    if not allow_cloud or not _is_ready(cloud):
        return wuzapi, cfg
    values, _hidden = _load(db, resolved)
    wuzapi_online = wuzapi is not None and cfg is not None and cfg.logged_in
    if _notices_channel(values, resolved) == "wuzapi" and wuzapi_online:
        return wuzapi, cfg
    return build_cloud_sender(db, resolved, transport=transport), ChannelState()


def can_start_conversation(client: Any, state: Any) -> bool:
    """O canal consegue escrever para quem nao falou com a loja nas ultimas 24 h?"""
    if client is None or state is None or not (state.connected and state.logged_in):
        return False
    return not isinstance(client, CloudSender) or bool(client.template_name)


def valid_template_name(name: str) -> bool:
    return re.fullmatch(r"[a-z0-9_]{0,512}", name) is not None
