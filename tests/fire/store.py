"""A loja de verdade, com a internet cortada: so alcanca o mundo de mentira, no proprio computador."""

from __future__ import annotations

import faulthandler
from pathlib import Path
import signal
import socket
import sys
from typing import Any

from tests.fire.setup import STORE_PORT, WORLD, WORLD_PORT, fire_settings

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import uvicorn

_CLASSIFIED = (
    '{"intent": "commercial_sales", "assigned_agent": "sales", "confidence": 0.95, '
    '"requires_human_handoff": false, "handoff_reason": null, "handoff_priority": "low"}'
)


def close_the_internet() -> None:
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: Any) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise ConnectionRefusedError("Rede fechada no teste de fogo")
        real_connect(self, address)

    socket.socket.connect = guarded  # type: ignore[method-assign]
    real_send = httpx.HTTPTransport.handle_request

    def redirected(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        # O Mercado Pago tem endereco fixo no codigo: aqui ele vira o de mentira
        if request.url.host == "api.mercadopago.com":
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=WORLD_PORT)
        return real_send(self, request)

    httpx.HTTPTransport.handle_request = redirected  # type: ignore[method-assign]


class PretendModel(BaseChatModel):
    """Responde sempre igual, mas demora e cai como um modelo de verdade."""

    @property
    def _llm_type(self) -> str:
        return "fire"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "PretendModel":
        return self

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        httpx.post(f"{WORLD}/llm", timeout=30.0).raise_for_status()
        text = "\n".join(str(m.content) for m in messages)
        if "Orchestrator Agent" in text and "assigned_agent" in text:
            answer = AIMessage(content=_CLASSIFIED)
        elif not any(isinstance(m, ToolMessage) for m in messages):
            call = {"name": "search_products", "args": {"query": "item de carga", "limit": 3}, "id": "fire_1"}
            answer = AIMessage(content="", tool_calls=[call])
        else:
            answer = AIMessage(content="Encontrei opções na loja. Quer que eu mostre?")
        return ChatResult(generations=[ChatGeneration(message=answer)])


def main() -> None:
    close_the_internet()
    # `kill -USR1` mostra onde cada parte da loja esta parada
    faulthandler.register(signal.SIGUSR1, all_threads=True)
    from app.agents.chat_service import ChatService
    from app.main import create_app

    settings = fire_settings(Path(sys.argv[1]))
    app = create_app(settings=settings)
    app.state.chat_service = ChatService(
        settings=settings,
        rag_service=app.state.rag_service,
        llm=PretendModel(),
        memory_store=app.state.chat_service.memory_store,
    )
    uvicorn.run(app, host="127.0.0.1", port=STORE_PORT, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
