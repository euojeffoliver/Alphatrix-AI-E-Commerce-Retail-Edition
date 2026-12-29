"""Muita gente ao mesmo tempo espera a vez, mas a loja nunca para por falta de conexao com o banco."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import time

from fastapi import FastAPI
import httpx
import pytest

from app.database import request_slots
from app.database.request_slots import AI_SLOTS, POOL_LIMIT, SHOP_SLOTS, RequestSlots
from app.exceptions import StoreBusyError
from tests.seed_fixtures import seed_database

SHOP, CHAT = "/api/v1/cart", "/api/v1/chat/message"


def _in_store(app: FastAPI, scenario: Callable[[httpx.AsyncClient], Awaitable[None]]) -> None:
    async def run() -> None:
        async with app.router.lifespan_context(app):
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                await asyncio.wait_for(scenario(client), 60)

    asyncio.run(run())


def test_a_crowd_at_the_door_does_not_freeze_the_store(test_app: FastAPI) -> None:
    async def scenario(client: httpx.AsyncClient) -> None:
        pool, most = test_app.state.db_manager.engine.pool, 0

        async def look() -> None:
            nonlocal most
            while True:
                most = max(most, pool.checkedout())
                await asyncio.sleep(0.005)

        watcher = asyncio.create_task(look())
        began = time.monotonic()
        pages = await asyncio.gather(*(client.get(["/", "/api/v1/products"][n % 2]) for n in range(200)))
        watcher.cancel()
        assert {page.status_code for page in pages} == {200}
        # A espera por conexao do SQLAlchemy dura 30 s: passar perto disso e a loja travada
        assert time.monotonic() - began < 20
        assert most <= SHOP_SLOTS
        assert pool.checkedout() == 0

    _in_store(test_app, scenario)


def test_whoever_enters_always_has_a_thread_and_a_connection() -> None:
    async def threads() -> float:
        import anyio.to_thread

        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert SHOP_SLOTS + AI_SLOTS <= asyncio.run(threads())
    # Sobra para WhatsApp, tarefas de fundo e rotas com duas sessoes
    assert POOL_LIMIT - SHOP_SLOTS - AI_SLOTS >= 20


def test_full_chat_never_takes_the_place_of_who_is_buying(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(request_slots, "_AI_WAIT", 0.05)

    async def scenario() -> None:
        slots = RequestSlots(shop=1, ai=1)
        leave_chat = await slots.take(CHAT)
        with pytest.raises(StoreBusyError):
            await slots.take(CHAT)
        leave_shop = await asyncio.wait_for(slots.take(SHOP), 1)
        leave_chat()
        # Sair duas vezes nao abre uma vaga a mais
        leave_chat()
        await slots.take(CHAT)
        with pytest.raises(StoreBusyError):
            await slots.take(CHAT)
        leave_shop()

    asyncio.run(scenario())


def test_waiting_too_long_gets_a_clear_answer_and_the_place_comes_back(
    test_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(request_slots, "_SHOP_WAIT", 0.05)

    async def scenario(client: httpx.AsyncClient) -> None:
        test_app.state.db_manager.slots = slots = RequestSlots(shop=1, ai=1)
        leave = await slots.take(SHOP)
        busy = await client.get("/api/v1/products")
        assert busy.status_code == 503
        assert busy.json()["error"]["message"] == "Muita gente na loja agora. Espere alguns segundos e tente de novo."
        # Quem nao usa a fila do banco segue respondendo
        assert (await client.get("/health")).status_code == 200
        leave()
        # Uma rota que termina em erro tambem devolve a vaga
        for path in ("/api/v1/products/nao-existe", "/api/v1/orders", "/api/v1/products"):
            last = await client.get(path)
        assert last.status_code == 200

    _in_store(test_app, scenario)
