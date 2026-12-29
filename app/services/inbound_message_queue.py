"""Mensagens que chegam dos canais externos: guardadas na chegada e apagadas so depois da resposta.

A resposta e gravada junto com a conversa. Se o servidor cair, outra volta do processo de fundo continua
de onde parou: refaz a resposta, so a envia, ou chama a equipe quando uma acao ja tinha sido feita.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import timedelta
from functools import partial
import hashlib
import logging
import time
from typing import Any, TypeVar
from weakref import WeakKeyDictionary, WeakValueDictionary

import anyio
from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.agents.chat_channels import ChannelEnvelope
from app.config import Settings
from app.core.channels.adapters import EvolutionAPIAdapter
from app.core.channels.base import IncomingChannelMessage
from app.core.channels.manager_gate import resolve_verified_channel_manager
from app.core.channels.whatsapp_cloud import MetaWhatsAppCloudAdapter
from app.database.base import utc_now
from app.database.models import (
    NotificationDispatchLog,
    NotificationRecipient,
    PendingInboundMessage,
    WebhookProcessedEvent,
)
from app.database.session import LEAVE_SLOT
from app.logging_config import redact_sensitive_text
from app.services.ai_quality_service import recorded_turn
from app.services.mercadopago_account import as_utc
from app.services.operations.common import _phone_matches
from app.services.staff_notifications import mark_reply, send_message, send_reply_once
from app.services.whatsapp_cloud_service import cloud_settings, meta_session_id
from app.services.whatsapp_conversation import (
    answered_alone,
    channel_is_off,
    conversation_options,
    has_conversation_options,
    join_messages,
    meta_adapter,
    typing_signal,
    understand_media,
)
from app.services.wuzapi_service import build_wuzapi_client_from_db

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Cada resposta da IA segura uma conexao do banco por segundos: o limite deixa conexoes livres para a loja
_MAX_PARALLEL_REPLIES = 8
_LEASE = timedelta(minutes=5)
_MAX_ATTEMPTS = 5
# Fora desta janela a Meta nao aceita mais a resposta, e o assunto do cliente ja passou
_TOO_LATE = timedelta(hours=24)
_BATCH = 20
# Quem escreve sem parar tambem e respondido
_LONGEST_READ_WAIT = timedelta(minutes=2)

_ASK_PHONE = "Seu número não aparece para nós. Escreva aqui seu telefone com DDD para o atendente falar com você."


class ReplyFailed(Exception):
    """A resposta nao ficou pronta agora; a mensagem continua guardada para nova tentativa."""


# Fila deste processo


class _ReplyQueue:
    """Conversas em paralelo, mas uma mensagem por vez em cada conversa."""

    def __init__(self, parallel: int) -> None:
        self.slots = anyio.CapacityLimiter(parallel)
        self.conversations: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.resuming: dict[int, asyncio.Task[None]] = {}


_reply_queues: WeakKeyDictionary[asyncio.AbstractEventLoop, _ReplyQueue] = WeakKeyDictionary()


def _queue_for(db: Session) -> _ReplyQueue:
    loop = asyncio.get_running_loop()
    queue = _reply_queues.get(loop)
    if queue is None:
        # Banco em memoria (testes) tem uma conexao so, que nao pode atender duas conversas juntas
        shared = isinstance(db.get_bind().pool, StaticPool)
        queue = _reply_queues[loop] = _ReplyQueue(1 if shared else _MAX_PARALLEL_REPLIES)
    return queue


async def answer_in_queue(db: Session, session_id: str, answer: Callable[[], T]) -> T:
    """Roda a resposta fora da fila principal do servidor, para a loja seguir atendendo."""
    queue = _queue_for(db)
    conversation = queue.conversations.get(session_id)
    if conversation is None:
        conversation = queue.conversations[session_id] = asyncio.Lock()
    # Quem espera a vez nao pode segurar uma conexao do banco nem a vaga de quem esta comprando
    await run_in_threadpool(db.close)
    if leave := db.info.get(LEAVE_SLOT):
        leave()
    async with conversation:
        return await anyio.to_thread.run_sync(answer, limiter=queue.slots)


# Chegada


def conversation_id(message: IncomingChannelMessage) -> str:
    sender = message.sender_external_id or "anon"
    if message.provider == "wuzapi":
        return f"wuzapi_{sender}"
    if message.provider == "meta_whatsapp":
        return meta_session_id(sender)
    return f"{'ig' if message.provider == 'instagram' else 'evo'}_{sender[:64]}"


def is_from_team(db: Session, message: IncomingChannelMessage) -> bool:
    """Quem esta na lista de avisos da loja nao e cliente: a IA nao responde nem abre atendimento.

    Gestor verificado e os comandos (aprovar produto, SAIR) seguem o caminho de sempre.
    """
    phone = message.sender_phone_e164
    if not phone or answered_alone(message.text):
        return False
    team = db.scalars(select(NotificationRecipient.whatsapp_phone))
    if not any(_phone_matches(phone, member) for member in team):
        return False
    return resolve_verified_channel_manager(db, channel=message.channel, sender_phone_e164=phone) is None


def _is_free() -> Any:
    return or_(PendingInboundMessage.leased_until.is_(None), PendingInboundMessage.leased_until < utc_now())


def accept_message(db: Session, message: IncomingChannelMessage, raw_bytes: bytes) -> tuple[int, int] | None:
    """Guarda a mensagem antes de responder. None quando ela ja foi respondida ou esta sendo.

    Devolve o numero dela e quantas tentativas ja houve, que valem como senha para responder.
    """
    event_id = message.event_id[:128]
    data = {name: value for name, value in asdict(message).items() if name != "media_bytes"}
    db.add(
        WebhookProcessedEvent(
            provider=message.provider, event_id=event_id, payload_hash=hashlib.sha256(raw_bytes).hexdigest()
        )
    )
    row = PendingInboundMessage(
        provider=message.provider, event_id=event_id, data_json=data, attempts=0, next_try_at=utc_now() + _LEASE
    )
    db.add(row)
    try:
        db.commit()
        return row.id, 0
    except IntegrityError:
        db.rollback()
    # O canal reenviou: so interessa se a tentativa anterior falhou e ninguem esta cuidando
    waiting = db.execute(
        select(PendingInboundMessage.id, PendingInboundMessage.attempts).where(
            PendingInboundMessage.provider == message.provider, PendingInboundMessage.event_id == event_id, _is_free()
        )
    ).first()
    return (waiting.id, waiting.attempts) if waiting else None


# Tempo de leitura: mensagens seguidas viram uma so


def _same_customer(db: Session, message: IncomingChannelMessage, row_id: int) -> list[PendingInboundMessage]:
    """Outras mensagens do cliente que ainda nao comecaram a ser respondidas."""
    rows = db.scalars(
        select(PendingInboundMessage)
        .where(
            PendingInboundMessage.provider == message.provider,
            PendingInboundMessage.id != row_id,
            PendingInboundMessage.attempts == 0,
            PendingInboundMessage.reply.is_(None),
            _is_free(),
        )
        .order_by(PendingInboundMessage.id)
    )
    return [
        row
        for row in rows
        if row.data_json["sender_external_id"] == message.sender_external_id
        and not answered_alone(row.data_json["text"])
    ]


def wait_for_more(db: Session, row_id: int, message: IncomingChannelMessage, seconds: int) -> float:
    """Espera o cliente terminar de escrever: cada mensagem recomeca o prazo de todas, ate o teto."""
    now = utc_now()
    alone = answered_alone(message.text)
    others = [] if alone or not seconds else _same_customer(db, message, row_id)
    until = now if alone else now + timedelta(seconds=seconds)
    if others:
        until = max(now, min(until, as_utc(others[0].created_at) + _LONGEST_READ_WAIT))
    db.execute(
        update(PendingInboundMessage)
        .where(PendingInboundMessage.id.in_([row_id, *(row.id for row in others)]), PendingInboundMessage.attempts == 0)
        .values(next_try_at=until)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return (until - now).total_seconds()


def _join_waiting(db: Session, row: PendingInboundMessage) -> None:
    """Junta nesta mensagem as outras do cliente e as tira da lista, no mesmo commit."""
    message = IncomingChannelMessage(**row.data_json)
    if not has_conversation_options(message.provider) or answered_alone(message.text):
        return
    if not conversation_options(db, message.provider)["read_wait"]:
        return
    joined = {row.id: message}
    for other in _same_customer(db, message, row.id):
        other_id, data = other.id, other.data_json
        left = db.execute(
            delete(PendingInboundMessage)
            .where(PendingInboundMessage.id == other_id, PendingInboundMessage.attempts == 0, _is_free())
            .execution_options(synchronize_session=False)
        )
        if left.rowcount == 1:
            db.expunge(other)
            joined[other_id] = IncomingChannelMessage(**data)
    if len(joined) > 1:
        row.data_json = {**row.data_json, **join_messages([joined[key] for key in sorted(joined)])}
    db.commit()


# Resposta


def _take(db: Session, ticket: tuple[int, int]) -> PendingInboundMessage | None:
    row_id, seen = ticket
    until = utc_now() + _LEASE
    taken = db.execute(
        update(PendingInboundMessage)
        .where(PendingInboundMessage.id == row_id, PendingInboundMessage.attempts == seen, _is_free())
        .values(attempts=seen + 1, leased_until=until, next_try_at=until)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return db.get(PendingInboundMessage, row_id, populate_existing=True) if taken.rowcount == 1 else None


def _put_back(db: Session, row_id: int, attempts: int) -> None:
    db.rollback()
    db.execute(
        update(PendingInboundMessage)
        .where(PendingInboundMessage.id == row_id, PendingInboundMessage.attempts == attempts)
        .values(leased_until=None, next_try_at=utc_now() + timedelta(seconds=30 * 2 ** (attempts - 1)))
        .execution_options(synchronize_session=False)
    )
    db.commit()


def _give_up(db: Session, row: PendingInboundMessage, message: IncomingChannelMessage) -> None:
    """Sai da fila e aparece em "Mensagens que nao sairam", no painel."""
    db.add(
        NotificationDispatchLog(
            event_type=f"webhook_reply_{row.provider}"[:48],
            department="whatsapp_reply",
            reference_code=row.event_id[:80],
            recipient_name="Cliente sem resposta",
            recipient_phone=message.sender_external_id,
            message=f"O cliente escreveu: {message.text}",
            provider="local_audit",
            status="failed",
            error_message="A mensagem do cliente ficou sem resposta.",
        )
    )
    db.delete(row)
    db.commit()


def _envelope(app: FastAPI, message: IncomingChannelMessage) -> ChannelEnvelope:
    is_meta = message.provider == "meta_whatsapp"
    metadata = dict(message.metadata)
    if is_meta:
        metadata["whatsapp_sender_phone"] = (message.sender_phone_e164 or "").lstrip("+")
    elif message.provider != "instagram":
        metadata.setdefault("whatsapp_sender_phone", message.sender_external_id or "")
    return ChannelEnvelope(
        text=message.text,
        session_id=conversation_id(message),
        channel=message.channel,
        sender_phone_e164=message.sender_phone_e164,
        # Sem telefone, o ID da Meta nao pode ser confundido com o numero de um gestor
        sender_external_id=None if is_meta and not message.sender_phone_e164 else message.sender_external_id,
        media_mime_type=message.media_mime_type,
        storage=getattr(app.state, "object_storage", None) if message.provider != "instagram" else None,
        metadata=metadata,
    )


class _MetaReply:
    """O canal oficial com os mesmos nomes do QR Code, para a resposta tambem levar o botao."""

    def __init__(self, adapter: MetaWhatsAppCloudAdapter) -> None:
        self.adapter = adapter

    def send_text_message(self, *, phone: str, body: str) -> dict[str, Any]:
        return self.adapter.send_text_message(to_recipient=phone, body=body)

    def send_link_button(self, *, phone: str, body: str, label: str, url: str) -> dict[str, Any]:
        return self.adapter.send_link_button(to_recipient=phone, body=body, label=label, url=url)


def _sender(
    app: FastAPI,
    db: Session,
    settings: Settings,
    message: IncomingChannelMessage,
    meta: MetaWhatsAppCloudAdapter | None,
) -> Callable[[str], Any] | None:
    """Como devolver a resposta neste canal; None quando ele nao esta ligado para enviar."""
    recipient = message.sender_external_id
    if not recipient:
        return None
    if message.provider == "wuzapi":
        client, _cfg = build_wuzapi_client_from_db(
            db, settings, transport=getattr(app.state, "wuzapi_http_transport", None)
        )
        return (lambda body: send_message(client, recipient, body)) if client is not None else None
    if message.provider == "meta_whatsapp":
        return (lambda body: send_message(_MetaReply(meta), recipient, body)) if meta is not None else None
    if message.provider == "evolution" and (
        settings.evolution_base_url and settings.evolution_api_key and settings.evolution_instance
    ):
        evolution = EvolutionAPIAdapter(
            settings=settings, transport=getattr(app.state, "evolution_http_transport", None)
        )
        return lambda body: evolution.send_text_message(to_recipient=recipient, body=body)
    return None


def _write_reply(
    app: FastAPI,
    db: Session,
    settings: Settings,
    row: PendingInboundMessage,
    message: IncomingChannelMessage,
) -> tuple[str, str | None]:
    """Roda a conversa e deixa a resposta gravada na mesma transacao dela."""

    def keep(text: str, handoff_id: int | None) -> None:
        if text and handoff_id and message.provider == "meta_whatsapp" and not message.sender_phone_e164:
            text = f"{text}\n\n{_ASK_PHONE}"
        row.reply = text

    envelope = _envelope(app, message)
    envelope.before_commit = keep
    # Uma acao ja gravada (reserva, troca) nao pode ser repetida: a equipe continua dali
    envelope.already_saved = row.acted
    envelope.interrupted = row.acted or row.attempts >= _MAX_ATTEMPTS

    def mark() -> None:
        row.acted = True

    envelope.mark_started = mark
    transports = (
        {
            "google_transport": getattr(app.state, "google_http_transport", None),
            "wuzapi_transport": getattr(app.state, "wuzapi_http_transport", None),
        }
        if message.provider == "wuzapi"
        else {}
    )
    with recorded_turn(conversation_id=envelope.session_id, channel=envelope.channel) as replies:
        if has_conversation_options(message.provider):
            understand_media(app, db, settings, message, envelope)
        result = app.state.chat_service.process_message(db, envelope=envelope, **transports)
        replies.append(result)
    if row.reply is None:
        keep(result.response, result.handoff_id)
        db.commit()
    return result.session_id, result.assigned_agent


def _deliver(
    db: Session, row: PendingInboundMessage, message: IncomingChannelMessage, send: Callable[[str], Any] | None
) -> bool:
    """Sai da lista no mesmo commit que marca o envio, e so entao envia: uma queda aqui nao repete a resposta."""
    marked = None
    if send is not None and row.reply:
        marked = mark_reply(
            db,
            provider=row.provider,
            recipient_phone=message.sender_external_id or "",
            message=row.reply,
            event_id=row.event_id,
        )
    left = db.execute(
        delete(PendingInboundMessage)
        .where(PendingInboundMessage.id == row.id, PendingInboundMessage.attempts == row.attempts)
        .execution_options(synchronize_session=False)
    )
    if left.rowcount != 1:
        # O prazo venceu e outro processo pegou a mensagem: quem responde e ele
        db.rollback()
        return False
    db.commit()
    return marked is not None and send_reply_once(db, marked, send) == "sent"


def _hold(db: Session, row: PendingInboundMessage, seconds: float) -> dict[str, Any] | None:
    """Tempo de resposta: a resposta ja esta gravada e espera na lista, sem ocupar banco nem vaga da IA."""
    row_id, attempts = row.id, row.attempts
    held = db.execute(
        update(PendingInboundMessage)
        .where(PendingInboundMessage.id == row_id, PendingInboundMessage.attempts == attempts)
        .values(leased_until=None, next_try_at=utc_now() + timedelta(seconds=seconds))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return {"held_seconds": seconds, "ticket": (row_id, attempts)} if held.rowcount == 1 else None


def answer_message(app: FastAPI, db: Session, settings: Settings, ticket: tuple[int, int]) -> dict[str, Any] | None:
    """Responde uma mensagem guardada. None se outro processo ja cuidou dela.

    A mensagem foi gravada antes de responder, entao uma queda no meio nao perde nada: ela volta
    para a fila e, depois de algumas tentativas, aparece no painel em "Mensagens que nao sairam".
    Com tempo de resposta ligado devolve `held_seconds` e a senha para enviar depois.
    """
    started = time.monotonic()
    row = _take(db, ticket)
    if row is None:
        return None
    row_id, attempts, provider = row.id, row.attempts, row.provider
    message = IncomingChannelMessage(**row.data_json)
    session_id, agent = conversation_id(message), None
    try:
        if row.reply is None and not row.acted:
            _join_waiting(db, row)
            message = IncomingChannelMessage(**row.data_json)
        if provider == "meta_whatsapp":
            settings = cloud_settings(db, settings)
        meta = meta_adapter(app, settings) if provider == "meta_whatsapp" else None
        if row.reply is None:
            session_id, agent = _write_reply(app, db, settings, row, message)
            if has_conversation_options(provider) and row.reply:
                left = conversation_options(db, provider)["reply_wait"] - (time.monotonic() - started)
                if left > 0:
                    return _hold(db, row, left)
        reply = row.reply
        sent = _deliver(db, row, message, _sender(app, db, settings, message, meta))
    except Exception as exc:
        logger.error(
            "Falha transitoria ao processar webhook %s (%s): %s - %s",
            provider,
            message.event_id,
            type(exc).__name__,
            redact_sensitive_text(str(exc))[:180],
        )
        _put_back(db, row_id, attempts)
        if attempts >= _MAX_ATTEMPTS and (left := db.get(PendingInboundMessage, row_id, populate_existing=True)):
            _give_up(db, left, message)
        raise ReplyFailed from exc
    return {
        "event_id": message.event_id,
        "session_id": session_id,
        "assigned_agent": agent,
        "reply_sent": sent,
        "reply": reply,
    }


# Fora do pedido do canal: espera, "digitando..." e envio


@asynccontextmanager
async def _typing(app: FastAPI, session_id: str, row_id: int) -> AsyncIterator[None]:
    signal = await run_in_threadpool(typing_signal, app, session_id, row_id)
    if signal is None:
        yield
        return
    show, every = signal

    async def keep() -> None:
        while True:
            await run_in_threadpool(show, True)
            await asyncio.sleep(every)

    task = asyncio.create_task(keep())
    try:
        yield
    finally:
        task.cancel()
    await run_in_threadpool(show, False)


def _is_time(db: Session, settings: Settings, row_id: int) -> bool:
    """Falso quando chegou outra mensagem do cliente: quem responde e a espera dela."""
    row = db.get(PendingInboundMessage, row_id)
    if row is None or as_utc(row.next_try_at) > utc_now():
        return False
    if channel_is_off(db, settings, row.provider):
        db.delete(row)
        db.commit()
        return False
    return True


async def _take_care(app: FastAPI, ticket: tuple[int, int], session_id: str, read_wait: float | None = None) -> None:
    """Uma mensagem guardada, da espera ate o envio. `read_wait` so em mensagem nova."""
    new_session, settings = app.state.db_manager.session_factory, app.state.settings
    try:
        if read_wait is not None:
            await asyncio.sleep(read_wait + 0.05)
            with new_session() as db:
                if not await run_in_threadpool(_is_time, db, settings, ticket[0]):
                    return
        async with _typing(app, session_id, ticket[0]):
            while True:
                with new_session() as db:
                    result = await answer_in_queue(
                        db, session_id, partial(answer_message, app, db, settings, ticket)
                    )
                if not result or "held_seconds" not in result:
                    return
                ticket = result["ticket"]
                await asyncio.sleep(result["held_seconds"])
    except ReplyFailed:
        pass  # ja registrado, e a mensagem volta na proxima tentativa
    except SQLAlchemyError as exc:
        logger.error("Falha transitoria ao processar webhook parado: %s", type(exc).__name__)


def answer_in_background(
    app: FastAPI, db: Session, ticket: tuple[int, int], session_id: str, read_wait: float | None = None
) -> asyncio.Task[None] | None:
    """Cuida da mensagem sem prender quem chamou. None quando este processo ja esta cuidando dela."""
    resuming, row_id = _queue_for(db).resuming, ticket[0]
    if row_id in resuming:
        return None
    task = resuming[row_id] = asyncio.create_task(_take_care(app, ticket, session_id, read_wait))
    task.add_done_callback(lambda _task: resuming.pop(row_id, None))
    return task


async def answer_after_reading(
    app: FastAPI, db: Session, ticket: tuple[int, int], message: IncomingChannelMessage, seconds: int
) -> None:
    """Mensagem nova: espera o cliente terminar e responde. O reenvio dela nao recomeca a espera."""
    if ticket[0] not in _queue_for(db).resuming:
        wait = await run_in_threadpool(wait_for_more, db, ticket[0], message, seconds)
        answer_in_background(app, db, ticket, conversation_id(message), wait)


# Retomada depois de uma queda


def _due_messages(db: Session, settings: Settings) -> list[tuple[tuple[int, int], str]]:
    """O que ficou parado. Descarta o canal que foi desligado e desiste do que passou da hora."""
    rows = db.scalars(
        select(PendingInboundMessage)
        .where(PendingInboundMessage.next_try_at <= utc_now(), _is_free())
        .order_by(PendingInboundMessage.id)
        .limit(_BATCH)
        .execution_options(populate_existing=True)
    ).all()
    due = []
    for row in rows:
        message = IncomingChannelMessage(**row.data_json)
        if channel_is_off(db, settings, row.provider):
            db.delete(row)
            db.commit()
        elif as_utc(row.created_at) < utc_now() - _TOO_LATE or (
            row.attempts >= _MAX_ATTEMPTS and row.reply is None
        ):
            _give_up(db, row, message)
        else:
            due.append(((row.id, row.attempts), conversation_id(message)))
    return due


async def resume_waiting_messages(app: FastAPI) -> list[asyncio.Task[None]]:
    """Retoma as mensagens paradas pela mesma fila das novas, sem segurar as outras tarefas."""
    new_session, settings = app.state.db_manager.session_factory, app.state.settings

    def read() -> list[tuple[tuple[int, int], str]]:
        with new_session() as db:
            return _due_messages(db, settings)

    due = await run_in_threadpool(read)
    if not due:
        return []
    with new_session() as db:
        started = [answer_in_background(app, db, ticket, session_id) for ticket, session_id in due]
    return [task for task in started if task is not None]
