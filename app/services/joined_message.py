"""Varias mensagens seguidas viram uma so, com foto e audio ja entendidos. Vale para o WhatsApp e o chat do site."""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import Any

from app.agents.chat_channels import ChannelEnvelope
from app.exceptions import AlphatrixBaseError
from app.logging_config import redact_sensitive_text
from app.services.multimodal_service import MultimodalService

logger = logging.getLogger(__name__)

# Cada foto ou audio e uma chamada paga: acima disso o cliente e convidado a escrever
MAX_MEDIA = {"image": 3, "audio": 5}
_NOT_UNDERSTOOD = {
    frozenset({"audio"}): "Não consegui ouvir seu áudio. Pode escrever para mim, por favor?",
    frozenset({"image"}): "Não consegui ver sua foto. Pode me dizer por escrito o que você procura?",
}
_NOTHING_UNDERSTOOD = "Não consegui abrir o que você mandou. Pode escrever para mim, por favor?"
_ALSO_SENT = {
    "image": "(Também mandei uma foto, que não pôde ser vista.)",
    "audio": "(Também mandei um áudio, que não pôde ser ouvido.)",
}


def understand_parts(
    reader: MultimodalService,
    envelope: ChannelEnvelope,
    parts: list[dict[str, Any]],
    *,
    allowed: dict[str, bool],
    read: Callable[[dict[str, Any]], tuple[Any, bytes, str, str]],
) -> list[str | None]:
    """Junta tudo no envelope e devolve o que foi dito em cada audio. Sem nada entendido, deixa pronto o pedido para escrever.

    `read` baixa e entende um arquivo: o resultado, os bytes, o tipo e o nome.
    """
    texts: list[str] = []
    images: list[Any] = []
    missed: list[str] = []
    heard: list[str | None] = []
    used = {"image": 0, "audio": 0}
    for part in parts:
        media = part["media"]
        if part["text"]:
            texts.append(part["text"])
        if not media:
            continue
        kind = media["kind"]
        used[kind] += 1
        result = None
        if allowed[kind] and used[kind] <= MAX_MEDIA[kind]:
            try:
                result, content, mime, name = read(media)
            except (AlphatrixBaseError, ValueError, TypeError) as exc:
                logger.warning(
                    "Falha ao entender foto ou áudio (%s, %s, %s): %s",
                    envelope.channel, kind, type(exc).__name__, redact_sensitive_text(str(exc))[:180],
                )
        if kind == "audio":
            heard.append(result.transcript if result else None)
        if result is None:
            missed.append(kind)
        elif kind == "audio":
            texts.append(result.transcript)
            envelope.modality = "audio"
        else:
            images.append(result)
            envelope.media_bytes, envelope.media_mime_type, envelope.media_filename = content, mime, name
    if texts:
        # Figurinha de "bom dia" junto de uma pergunta nao pode virar so um cumprimento
        images = [image for image in images if image.image_kind != "greeting"]
    if images:
        envelope.modality = "image"
        envelope.media_context = _together(images)
        if not texts:
            texts.append(reader.image_question(images[-1], None))
    if texts:
        envelope.text = "\n".join([*texts, *(_ALSO_SENT[kind] for kind in dict.fromkeys(missed))])
    elif missed:
        envelope.ready_reply = _NOT_UNDERSTOOD.get(frozenset(missed), _NOTHING_UNDERSTOOD)
    return heard


def _together(images: list[Any]) -> dict[str, Any]:
    """Os agentes recebem uma analise so: a da ultima foto, com o resumo de todas."""
    context = images[-1].to_dict()
    if len(images) > 1:
        context["summary"] = " | ".join(f"Foto {n}: {image.summary}" for n, image in enumerate(images, 1))
    return context
