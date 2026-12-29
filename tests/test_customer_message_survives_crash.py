"""Mensagem do cliente guardada na chegada: queda do servidor nao deixa ninguem sem resposta."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from datetime import timedelta
import json
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agents.chat_service import ChatService
from app.core.channels.base import IncomingChannelMessage
from app.database.base import utc_now
from app.database.models import HumanHandoff, Message, NotificationDispatchLog, PendingInboundMessage, Product, Reservation
from app.services import inbound_message_queue as queue
from app.services.staff_notifications import IN_DOUBT, retry_pending_notifications
from app.services.wuzapi_service import save_wuzapi_config, set_ai_replies
from app.tools.registry import execute_authorized_tool
from tests.seed_fixtures import seed_database

PHONE = "5511977770000"
QUESTION = "Qual o preco da AX-001?"


class ServerDied(BaseException):
    """Como uma queda: nenhum `except Exception` consegue tratar."""


class Shop:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.sent: list[str] = []
        self.gateway_up = True
        app.state.wuzapi_http_transport = httpx.MockTransport(self._gateway)
        app.state.chat_service = ChatService(
            settings=app.state.settings, rag_service=app.state.rag_service, use_configured_llm=False
        )

    def _gateway(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/send/text":
            if not self.gateway_up:
                return httpx.Response(503, json={"error": "fora do ar"})
            self.sent.append(json.loads(request.content)["Body"])
        return httpx.Response(200, json={"code": 200, "data": {"Id": "1", "Connected": True, "LoggedIn": True}})

    def db(self) -> Any:
        return self.app.state.db_manager.session_factory()

    def receive(self, event_id: str = "m1", body: str = QUESTION) -> tuple[int, int] | None:
        message = IncomingChannelMessage(
            provider="wuzapi", channel="whatsapp_wuzapi", event_id=event_id, text=body,
            sender_phone_e164=f"+{PHONE}", sender_external_id=PHONE, metadata={"whatsapp_sender_phone": PHONE},
        )
        with self.db() as db:
            return queue.accept_message(db, message, b"{}")

    def answer(self, ticket: tuple[int, int]) -> dict[str, Any] | None:
        with self.db() as db:
            return queue.answer_message(self.app, db, self.app.state.settings, ticket)

    def later(self, **values: Any) -> None:
        """O prazo de quem estava respondendo venceu."""
        past = utc_now() - timedelta(seconds=1)
        with self.db() as db:
            db.execute(update(PendingInboundMessage).values(next_try_at=past, leased_until=None, **values))
            db.commit()

    def resume(self, times: int = 1) -> None:
        async def run() -> None:
            tasks = [task for _ in range(times) for task in await queue.resume_waiting_messages(self.app)]
            await asyncio.gather(*tasks)

        asyncio.run(run())

    def count(self, model: Any, *where: Any) -> int:
        with self.db() as db:
            return db.scalar(select(func.count(model.id)).where(*where)) or 0

    @property
    def waiting(self) -> int:
        return self.count(PendingInboundMessage)


@pytest.fixture
def shop(test_app: FastAPI) -> Iterator[Shop]:
    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db, settings=test_app.state.settings)
            save_wuzapi_config(
                db, test_app.state.settings, base_url="http://wuzapi.local:8080", user_token="t", webhook_secret="s" * 12
            )
        yield Shop(test_app)


def _die(*_args: object, **_kwargs: object) -> None:
    raise ServerDied


def test_message_is_answered_once_and_leaves_the_list(shop: Shop) -> None:
    ticket = shop.receive()
    assert ticket and shop.waiting == 1
    # O canal reenvia antes da resposta e depois dela
    assert shop.receive() == ticket
    assert shop.answer(ticket)["reply_sent"] is True
    assert shop.receive() is None and shop.answer(ticket) is None
    assert len(shop.sent) == 1 and shop.waiting == 0


def test_text_is_encrypted_while_it_waits(shop: Shop) -> None:
    shop.receive()
    with shop.db() as db:
        stored = str(db.execute(text("SELECT data_json FROM pending_inbound_messages")).scalar())
    assert QUESTION not in stored and PHONE not in stored


def test_crash_before_the_turn_comes(shop: Shop) -> None:
    shop.receive()
    shop.resume()
    assert not shop.sent  # ainda pode estar na fila de quem recebeu
    shop.later()
    shop.resume()
    assert len(shop.sent) == 1 and shop.waiting == 0


def test_crash_while_the_ai_thinks(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr("app.agents.chat_service.build_multi_agent_graph", _die)
        shop.answer(shop.receive())
    assert not shop.sent and shop.receive() is None  # o reenvio nao atropela quem esta respondendo
    shop.later()
    shop.resume()
    assert len(shop.sent) == 1 and shop.waiting == 0
    assert shop.count(Message, Message.sender == "user") == 1


def test_crash_between_the_answer_and_the_send(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(queue, "_deliver", _die)
        shop.answer(shop.receive())
    # A IA nao e chamada de novo: a resposta ja estava gravada
    monkeypatch.setattr(shop.app.state.chat_service, "process_message", _die)
    shop.later()
    shop.resume()
    assert len(shop.sent) == 1 and shop.waiting == 0 and shop.count(Message) == 2


def test_action_already_done_is_not_repeated(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reserva foi gravada e o servidor caiu antes de responder: quem continua e a equipe."""

    class ReservesThenDies:
        def __init__(self, runtime: Any) -> None:
            self.ctx = runtime.tool_ctx

        def invoke(self, _state: Any) -> None:
            product = self.ctx.db.scalar(select(Product.id).where(Product.is_active).order_by(Product.id))
            done = execute_authorized_tool(
                agent_name="sales", tool_name="create_reservation", ctx=self.ctx,
                tool_args={"product_id": product, "fulfillment": "delivery", "quantity": 1, "customer_name": "Cliente",
                           "customer_phone": PHONE, "payment_method": "pix"},
            )
            assert done["ok"], done
            raise ServerDied

    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(
            "app.agents.chat_service.build_multi_agent_graph", lambda runtime, **_: ReservesThenDies(runtime)
        )
        shop.answer(shop.receive())
    monkeypatch.setattr("app.agents.chat_service.build_multi_agent_graph", _die)
    shop.later()
    shop.resume()
    assert len(shop.sent) == 1 and "atendente" in shop.sent[0]
    assert shop.count(HumanHandoff) == 1 and shop.waiting == 0
    assert shop.count(Message, Message.sender == "user") == 1 and shop.count(Reservation) == 1


def test_two_processes_answer_only_once(shop: Shop) -> None:
    ticket = shop.receive()
    with shop.db() as first, shop.db() as second:
        assert queue._take(first, ticket) is not None
        assert queue._take(second, ticket) is None and queue._take(second, (ticket[0], 1)) is None
    shop.later()
    shop.resume(times=2)
    assert shop.answer(ticket) is None
    assert len(shop.sent) == 1


def test_gateway_down_goes_to_the_resend_queue(shop: Shop) -> None:
    shop.gateway_up = False
    assert shop.answer(shop.receive())["reply_sent"] is False
    assert shop.waiting == 0
    assert shop.count(NotificationDispatchLog, NotificationDispatchLog.status == "pending_retry") == 1


def test_ai_turned_off_after_the_crash_answers_nobody(shop: Shop) -> None:
    shop.receive()
    with shop.db() as db:
        set_ai_replies(db, enabled=False, actor=None)
    shop.later()
    shop.resume()
    assert not shop.sent and shop.waiting == 0


def test_old_message_is_shown_to_the_store_instead(shop: Shop) -> None:
    shop.receive()
    shop.later(created_at=utc_now() - timedelta(hours=25))
    shop.resume()
    assert not shop.sent and shop.waiting == 0
    assert shop.count(NotificationDispatchLog, NotificationDispatchLog.status == "failed") == 1


def test_repeated_failure_calls_the_team(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise KeyError("erro que ninguem previu")

    monkeypatch.setattr("app.agents.chat_service.build_multi_agent_graph", broken)
    shop.receive()
    for _ in range(4):
        shop.later()
        shop.resume()
        assert shop.waiting == 1 and not shop.sent
    shop.later()
    shop.resume()
    assert shop.waiting == 0 and "atendente" in shop.sent[0]
    assert shop.count(HumanHandoff) == 1 and shop.count(Message, Message.sender == "user") == 1


def test_nothing_works_and_the_store_is_told(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("banco de conversas fora")

    monkeypatch.setattr(shop.app.state.chat_service, "process_message", broken)
    shop.receive()
    for _ in range(5):
        shop.later()
        shop.resume()
    assert shop.waiting == 0
    assert shop.count(NotificationDispatchLog, NotificationDispatchLog.status == "failed") == 1


@pytest.mark.parametrize("trouble", [ServerDied, KeyError])
def test_only_searching_never_calls_the_team(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, trouble: type[BaseException]
) -> None:
    """A pesquisa grava a limpeza de uma reserva vencida de outra pessoa; isso nao e acao deste cliente."""
    with shop.db() as db:
        product = db.scalar(select(Product.id).where(Product.is_active))
        db.add(Reservation(
            reservation_code="RES-20260101-AAAAAA", product_id=product, quantity=1, status="active",
            expires_at=utc_now() - timedelta(seconds=5),
        ))
        db.commit()

    class Graph:
        def __init__(self, runtime: Any) -> None:
            self.ctx = runtime.tool_ctx

        def invoke(self, _state: Any) -> None:
            found = execute_authorized_tool(
                agent_name="sales", tool_name="search_products", tool_args={"query": "cafeteira"}, ctx=self.ctx
            )
            assert found["ok"]
            raise trouble

    with monkeypatch.context() as patch, pytest.raises((ServerDied, queue.ReplyFailed)):
        patch.setattr("app.agents.chat_service.build_multi_agent_graph", lambda runtime, **_: Graph(runtime))
        shop.answer(shop.receive())
    assert shop.count(Reservation, Reservation.status == "active") == 0
    shop.later()
    shop.resume()
    assert shop.count(HumanHandoff) == 0 and len(shop.sent) == 1
    assert shop.count(Message, Message.sender == "user") == 1


def _break_after_send(shop: Shop, trouble: Callable[[], None]) -> None:
    def gateway(request: httpx.Request) -> httpx.Response:
        answer = shop._gateway(request)
        if request.url.path == "/chat/send/text":
            trouble()
        return answer

    shop.app.state.wuzapi_http_transport = httpx.MockTransport(gateway)


def _insist(shop: Shop) -> None:
    """Tudo que o processo de fundo tentaria depois, com o WhatsApp bom de novo."""
    shop.app.state.wuzapi_http_transport = httpx.MockTransport(shop._gateway)
    shop.later()
    shop.resume()
    with shop.db() as db:
        retry_pending_notifications(
            db, settings=shop.app.state.settings, wuzapi_transport=shop.app.state.wuzapi_http_transport,
            ignore_backoff=True,
        )


def _in_doubt(shop: Shop) -> int:
    return shop.count(NotificationDispatchLog, NotificationDispatchLog.error_message == IN_DOUBT)


def test_crash_right_after_the_send_does_not_repeat(shop: Shop) -> None:
    _break_after_send(shop, _die)
    with pytest.raises(ServerDied):
        shop.answer(shop.receive())
    _insist(shop)
    assert len(shop.sent) == 1 and shop.waiting == 0 and _in_doubt(shop) == 1


def test_busy_database_after_the_send_does_not_repeat(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.staff_notifications.time.sleep", lambda _seconds: None)
    armed: list[int] = []

    def refuse(_session: Session) -> None:
        if armed:
            raise OperationalError("COMMIT", {}, Exception("database is locked"))

    _break_after_send(shop, lambda: armed.append(1))
    event.listen(Session, "before_commit", refuse)
    try:
        shop.answer(shop.receive())
    finally:
        event.remove(Session, "before_commit", refuse)
    _insist(shop)
    assert len(shop.sent) == 1 and shop.waiting == 0 and _in_doubt(shop) == 1


def test_no_answer_from_whatsapp_does_not_repeat(shop: Shop) -> None:
    def silence() -> None:
        raise httpx.ReadTimeout("sem resposta")

    _break_after_send(shop, silence)
    assert shop.answer(shop.receive())["reply_sent"] is False
    _insist(shop)
    assert len(shop.sent) == 1 and _in_doubt(shop) == 1
