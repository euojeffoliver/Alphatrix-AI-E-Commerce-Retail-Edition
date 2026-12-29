"""Fila de entrada do banco: a requisicao espera a vez antes de pegar uma conexao, sem segurar nada.

Sem ela, no pico, todas as threads esperam uma conexao enquanto quem tem conexao espera uma thread.
Ninguem anda, e a loja inteira para.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final
from weakref import WeakKeyDictionary

from app.exceptions import StoreBusyError

# As duas somadas dao as 40 threads do servidor: quem entrou sempre tem uma para trabalhar
SHOP_SLOTS: Final = 30
# Uma conversa ocupa a vaga por segundos: com vagas proprias, ela nunca toma as de quem esta comprando
AI_SLOTS: Final = 10
# Vagas acima, mais respostas do WhatsApp, tarefas de fundo e a segunda sessao que algumas rotas abrem
POOL_KEPT: Final = 20
POOL_LIMIT: Final = 60

_SHOP_WAIT: Final = 15.0
_AI_WAIT: Final = 30.0
_AI_PATHS: Final = ("/api/v1/chat/", "/api/v1/admin/assistant", "/api/v1/admin/ai")


class RequestSlots:
    def __init__(self, shop: int = SHOP_SLOTS, ai: int = AI_SLOTS) -> None:
        self._sizes = (shop, ai)
        self._by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[asyncio.Semaphore, asyncio.Semaphore]] = (
            WeakKeyDictionary()
        )

    async def take(self, path: str) -> Callable[[], None]:
        """Espera a vez e devolve como sair da vaga. Sair duas vezes nao faz mal."""
        loop = asyncio.get_running_loop()
        if loop not in self._by_loop:
            self._by_loop[loop] = (asyncio.Semaphore(self._sizes[0]), asyncio.Semaphore(self._sizes[1]))
        is_ai = path.startswith(_AI_PATHS)
        slots = self._by_loop[loop][is_ai]
        try:
            async with asyncio.timeout(_AI_WAIT if is_ai else _SHOP_WAIT):
                await slots.acquire()
        except TimeoutError as exc:
            raise StoreBusyError from exc
        taken = True

        def leave() -> None:
            nonlocal taken
            if taken:
                taken = False
                slots.release()

        return leave
