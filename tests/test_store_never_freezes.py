"""Uma resposta demorada da IA nunca para a loja, e cada conversa continua em ordem."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
import threading
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from app.routes import webhooks
from app.services import inbound_message_queue

WUZAPI = "/api/v1/webhooks/wuzapi"


def _message(phone: str, message_id: str) -> dict[str, Any]:
    jid = f"{phone}@s.whatsapp.net"
    return {
        "type": "Message",
        "event": {"Info": {"ID": message_id, "Chat": jid, "Sender": jid}, "Message": {"conversation": message_id}},
    }


class SlowAI:
    """IA que so responde quando o teste deixa."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.started: list[str] = []
        self.finished: list[str] = []

    def process_message(self, _db: object, *, envelope: Any, **_: object) -> SimpleNamespace:
        self.started.append(envelope.text)
        assert self.release.wait(20)
        self.finished.append(envelope.text)
        return SimpleNamespace(
            response="", session_id=envelope.session_id, assigned_agent="Vendas", handoff_id=None,
            intent="sales", requires_human_handoff=False,
        )


@pytest.fixture
def slow_ai(test_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> SlowAI:
    ai = SlowAI()
    monkeypatch.setattr(webhooks, "verify_wuzapi_webhook_token", lambda *_a, **_k: True)
    monkeypatch.setattr(webhooks, "ai_replies_enabled", lambda *_: True)
    return ai


async def _until(condition: Callable[[], bool]) -> None:
    limit = time.monotonic() + 15
    while not condition():
        assert time.monotonic() < limit, "o servidor ficou parado"
        await asyncio.sleep(0.02)


def _with_app(app: FastAPI, ai: SlowAI, scenario: Callable[[httpx.AsyncClient], Awaitable[None]]) -> None:
    async def run() -> None:
        async with app.router.lifespan_context(app):
            app.state.chat_service = ai
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                try:
                    await asyncio.wait_for(scenario(client), 30)
                finally:
                    ai.release.set()

    asyncio.run(run())


def test_store_and_payments_answer_while_the_ai_is_thinking(test_app: FastAPI, slow_ai: SlowAI) -> None:
    async def scenario(client: httpx.AsyncClient) -> None:
        messages = [
            asyncio.create_task(client.post(WUZAPI, json=_message(f"551199999000{n}", f"m{n}"))) for n in range(3)
        ]
        await _until(lambda: len(slow_ai.started) == 3)
        page = await client.get("/api/v1/store/config")
        assert page.status_code == 200
        # O aviso de pagamento tambem passa na frente (aqui sem assinatura, por isso recusado)
        payment = await client.post("/api/v1/webhooks/mercadopago", json={"data": {"id": "1"}})
        assert payment.status_code == 401
        assert slow_ai.finished == []
        # Cada resposta em andamento usa no maximo uma conexao
        await _until(lambda: test_app.state.db_manager.engine.pool.checkedout() <= 3)
        slow_ai.release.set()
        assert [r.json()["status"] for r in await asyncio.gather(*messages)] == ["processed"] * 3

    _with_app(test_app, slow_ai, scenario)


def test_repeated_message_is_answered_once(test_app: FastAPI, slow_ai: SlowAI) -> None:
    async def scenario(client: httpx.AsyncClient) -> None:
        same = [asyncio.create_task(client.post(WUZAPI, json=_message("5511999990001", "igual"))) for _ in range(3)]
        await _until(lambda: len(slow_ai.started) == 1)
        slow_ai.release.set()
        results = sorted(r.json()["status"] for r in await asyncio.gather(*same))
        assert results == ["duplicate_ignored", "duplicate_ignored", "processed"]
        assert slow_ai.started == ["igual"]

    _with_app(test_app, slow_ai, scenario)


def test_conversations_run_together_but_each_one_in_order() -> None:
    """Varias conversas andam juntas, ate o limite, e nenhuma se atropela."""
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(pool=None), close=lambda: None, info={})
    guard = threading.Lock()
    running: list[str] = []
    order: dict[str, list[int]] = {}
    peak = 0

    def answer(session: str, number: int) -> None:
        nonlocal peak
        with guard:
            assert session not in running
            running.append(session)
            peak = max(peak, len(running))
        time.sleep(0.05)
        with guard:
            running.remove(session)
            order.setdefault(session, []).append(number)

    async def run() -> None:
        async with asyncio.TaskGroup() as group:
            for number in range(3):
                for person in range(12):
                    session = f"wuzapi_{person}"
                    group.create_task(inbound_message_queue.answer_in_queue(db, session, partial(answer, session, number)))

    asyncio.run(run())
    assert 1 < peak <= inbound_message_queue._MAX_PARALLEL_REPLIES
    assert all(numbers == [0, 1, 2] for numbers in order.values()) and len(order) == 12
