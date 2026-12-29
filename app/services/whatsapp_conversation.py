"""Como a IA conversa em cada WhatsApp (QR Code e API oficial): foto, audio, tempos e "digitando..."."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.chat_channels import ChannelEnvelope
from app.config import Settings
from app.core.audit import record_audit_log
from app.core.channels.approval_handler import parse_whatsapp_approval_command
from app.core.channels.base import IncomingChannelMessage
from app.core.channels.whatsapp_cloud import MetaWhatsAppCloudAdapter
from app.database.models import Conversation, PendingInboundMessage, User
from app.exceptions import AlphatrixBaseError, DomainValidationError
from app.services.human_pause import open_pause
from app.services.joined_message import MAX_MEDIA, understand_parts
from app.services.marketing_consent import is_stop_request
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.whatsapp_cloud_service import cloud_settings
from app.services.wuzapi_service import ai_replies_enabled, build_wuzapi_client_from_db, set_ai_replies

logger = logging.getLogger(__name__)

# Cada conexao tem os proprios ajustes; canal fora daqui responde na hora e so le texto
_KEYS = {"wuzapi": "whatsapp_conversation", "meta_whatsapp": "whatsapp_cloud_conversation"}
DEFAULTS: dict[str, Any] = {"read_image": True, "read_audio": True, "read_wait": 15, "reply_wait": 0, "typing": True}
READ_WAITS = (0, 10, 15, 20, 25, 30, 35, 40, 45, 50, 60)
REPLY_WAITS = (0, 3, 5, 10, 15, 20, 30)

_MAX_AUDIO_SECONDS = 300
_EXTENSIONS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
    "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/webm": ".webm",
}
# O WhatsApp apaga o "digitando..." sozinho em poucos segundos; na API oficial ele dura 25
_TYPING_EVERY_SECONDS = 8.0
_META_TYPING_EVERY_SECONDS = 20.0


# Opcoes do painel


def has_conversation_options(provider: str) -> bool:
    return provider in _KEYS


def conversation_options(db: Session, provider: str = "wuzapi") -> dict[str, Any]:
    return get_panel_setting(db, _KEYS[provider], DEFAULTS)


def save_conversation_options(db: Session, *, enabled: bool, options: dict[str, Any], actor: User | None) -> None:
    set_panel_setting(db, _KEYS["wuzapi"], options, actor=actor)
    record_audit_log(
        db, action="wuzapi.conversation_changed", entity_type="installation", actor_user=actor, after_data=options
    )
    set_ai_replies(db, enabled=enabled, actor=actor)


def save_cloud_conversation_options(
    db: Session, *, options: dict[str, Any], actor: User | None, audit: dict[str, Any] | None = None
) -> None:
    """Na API oficial nao ha chave da IA: quem desliga o canal para as respostas."""
    before = conversation_options(db, "meta_whatsapp")
    set_panel_setting(db, _KEYS["meta_whatsapp"], options, actor=actor)
    record_audit_log(
        db,
        action="whatsapp_cloud.conversation_changed",
        entity_type="installation",
        actor_user=actor,
        before_data=before,
        after_data=options,
        **(audit or {}),
    )
    db.commit()


# O que chegou


def media_in(message: dict[str, Any]) -> dict[str, Any] | None:
    """Endereco da foto ou do audio. O arquivo so e baixado na hora de responder."""
    for kind in ("image", "audio"):
        node = message.get(f"{kind}Message")
        if isinstance(node, dict):
            return {
                "kind": kind,
                "caption": str(node.get("caption") or "").strip(),
                "seconds": node.get("seconds") or 0,
                "file": {
                    "Url": node.get("URL") or node.get("url") or "",
                    "DirectPath": node.get("directPath") or "",
                    "MediaKey": node.get("mediaKey") or "",
                    "Mimetype": node.get("mimetype") or "",
                    "FileEncSHA256": node.get("fileEncSHA256") or "",
                    "FileSHA256": node.get("fileSHA256") or "",
                    "FileLength": node.get("fileLength") or 0,
                },
            }
    return None


def answered_alone(text: str) -> bool:
    """Comandos que valem pela mensagem inteira: junto com outra, deixariam de ser reconhecidos."""
    return is_stop_request(text) or parse_whatsapp_approval_command(text) is not None


def _parts(message: IncomingChannelMessage) -> list[dict[str, Any]]:
    if parts := message.metadata.get("parts"):
        return parts
    media = message.metadata.get("media")
    return [{"text": media["caption"] if media else message.text, "media": media}]


def join_messages(messages: list[IncomingChannelMessage]) -> dict[str, Any]:
    """Texto e metadados de uma mensagem so, com tudo que o cliente mandou em ordem."""
    return {
        "text": "\n".join(message.text for message in messages),
        "metadata": {**messages[0].metadata, "parts": [part for message in messages for part in _parts(message)]},
    }


# Foto e audio


def _safe_file(file: dict[str, Any]) -> dict[str, Any]:
    """Quem manda a mensagem escreve o endereco: so vale o que aponta para o proprio WhatsApp."""
    url = urlparse(str(file["Url"]))
    if url.scheme != "https" or not (url.hostname or "").endswith(".whatsapp.net"):
        file = {**file, "Url": ""}
    path = str(file["DirectPath"])
    if path and (not path.startswith("/") or path.startswith("//")):
        file = {**file, "DirectPath": ""}
    if not file["Url"] and not file["DirectPath"]:
        raise DomainValidationError("Endereço do arquivo não é do WhatsApp.")
    return file


def _downloader(
    app: FastAPI, db: Session, settings: Settings, provider: str
) -> Callable[[dict[str, Any]], bytes] | None:
    """Como baixar um arquivo desta conexao; None quando ela esta fora."""
    if provider == "meta_whatsapp":
        meta = meta_adapter(app, settings)
        return (lambda media: meta.download_media(media["file"]["Id"])[0]) if meta is not None else None
    client, _cfg = build_wuzapi_client_from_db(
        db, settings, transport=getattr(app.state, "wuzapi_http_transport", None)
    )
    return (lambda media: client.download_media(media["kind"], _safe_file(media["file"]))) if client else None


def _opus_seconds(content: bytes) -> float:
    """Duracao da gravacao de voz: a ultima pagina do OGG diz quantas amostras ja passaram, a 48 mil por segundo."""
    last = content.rfind(b"OggS")
    if last < 0 or b"OpusHead" not in content[:128]:
        return 0.0
    return int.from_bytes(content[last + 6 : last + 14], "little", signed=True) / 48_000


def _read(
    app: FastAPI, download: Callable[[dict[str, Any]], bytes], media: dict[str, Any]
) -> tuple[Any, bytes, str, str]:
    """Baixa e entende um arquivo. Devolve o resultado, os bytes, o tipo e o nome."""
    kind, file = media["kind"], media["file"]
    mime = str(file["Mimetype"]).split(";")[0].strip().lower()
    limit = app.state.settings.max_upload_size_bytes
    if mime not in _EXTENSIONS:
        raise DomainValidationError(f"Formato não aceito: {mime[:40]}")
    if int(file["FileLength"]) > limit or int(media["seconds"]) > _MAX_AUDIO_SECONDS:
        raise DomainValidationError("Arquivo grande ou longo demais.")
    content = download(media)
    name = f"whatsapp{_EXTENSIONS[mime]}"
    reader = app.state.multimodal_service
    if kind == "audio":
        if _opus_seconds(content) > _MAX_AUDIO_SECONDS:
            raise DomainValidationError("Áudio longo demais.")
        return reader.read_audio(filename=name, content=content), content, mime, name
    return reader.read_image(filename=name, content=content, caption=media["caption"] or None), content, mime, name


def understand_media(
    app: FastAPI, db: Session, settings: Settings, message: IncomingChannelMessage, envelope: ChannelEnvelope
) -> None:
    """Troca foto e audio pelo que a IA entendeu deles. Sem nada entendido, deixa pronto o pedido para escrever."""
    envelope.metadata = {k: v for k, v in envelope.metadata.items() if k not in {"media", "parts"}}
    parts = _parts(message)
    if envelope.interrupted or not any(part["media"] for part in parts):
        return
    options = conversation_options(db, message.provider)
    download = _downloader(app, db, settings, message.provider)
    # Com a equipe atendendo a IA nao responde: ler o arquivo so gastaria
    can_read = download is not None and not _is_paused(db, envelope.session_id or "")
    understand_parts(
        app.state.multimodal_service,
        envelope,
        parts,
        allowed={kind: can_read and options[f"read_{kind}"] for kind in MAX_MEDIA},
        read=lambda media: _read(app, download, media),
    )


def _is_paused(db: Session, session_id: str) -> bool:
    conversation = db.scalar(select(Conversation).where(Conversation.session_id == session_id))
    return conversation is not None and open_pause(db, conversation) is not None


# API oficial e "digitando..."


def meta_adapter(app: FastAPI, settings: Settings) -> MetaWhatsAppCloudAdapter | None:
    """`settings` ja com a conta do painel (`cloud_settings`). None com o canal desligado."""
    if not (settings.meta_whatsapp_token and settings.meta_whatsapp_phone_number_id):
        return None
    return MetaWhatsAppCloudAdapter(
        settings=settings, transport=getattr(app.state, "meta_whatsapp_transport", None)
    )


def channel_is_off(db: Session, settings: Settings, provider: str) -> bool:
    """Desligada no painel: o que estava na fila desta conexao nao e mais respondido."""
    if provider == "wuzapi":
        return not ai_replies_enabled(db)
    return provider == "meta_whatsapp" and not cloud_settings(db, settings).meta_whatsapp_token


def typing_signal(app: FastAPI, session_id: str, row_id: int) -> tuple[Callable[[bool], None], float] | None:
    """Liga e desliga o "digitando..." e de quanto em quanto tempo repetir. None quando nao deve aparecer."""
    with app.state.db_manager.session_factory() as db:
        row = db.get(PendingInboundMessage, row_id)
        if row is None or not has_conversation_options(row.provider):
            return None
        if (
            not conversation_options(db, row.provider)["typing"]
            or channel_is_off(db, app.state.settings, row.provider)
            or _is_paused(db, session_id)
        ):
            return None
        if row.provider == "meta_whatsapp":
            meta, message_id = meta_adapter(app, cloud_settings(db, app.state.settings)), row.event_id
            if meta is None:
                return None
            every = _META_TYPING_EVERY_SECONDS

            def signal(active: bool) -> None:
                # A Meta nao tem como desligar: some com a resposta ou em 25 s
                if active:
                    meta.send_typing(message_id=message_id)
        else:
            client, _cfg = build_wuzapi_client_from_db(
                db, app.state.settings, transport=getattr(app.state, "wuzapi_http_transport", None)
            )
            if client is None:
                return None
            every, phone = _TYPING_EVERY_SECONDS, session_id.removeprefix("wuzapi_")

            def signal(active: bool) -> None:
                client.send_typing(phone=phone, active=active)

    def show(active: bool) -> None:
        try:
            signal(active)
        except AlphatrixBaseError as exc:
            # So um enfeite: a resposta sai do mesmo jeito
            logger.debug("Digitando nao enviado: %s", type(exc).__name__)

    return show, every
