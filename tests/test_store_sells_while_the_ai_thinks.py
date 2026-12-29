"""Enquanto a IA pensa, outra pessoa consegue gravar no banco: comprar, pagar, reservar."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, time, timedelta
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from sqlalchemy import select, update

from app.agents.chat_service import ChannelEnvelope, ChatService
from app.agents.orchestrator import ROUTE_TOOL
from app.database.base import utc_now
from app.database.models import Conversation, Inventory, Message, Product, Reservation
from app.services import operations_service
from app.timezone_utils import now_brasilia
from app.tools import registry
from app.tools.registry import ToolContext, execute_authorized_tool
from tests.seed_fixtures import seed_database


class AIThatTriesToBuy(BaseChatModel):
    """A cada resposta, tenta gravar por outra conexao, como faria outro cliente."""

    db_file: str
    product_id: int
    busy: list[str] = []
    asked: list[str] = []
    fails: bool = False
    offered: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "buyer"

    def bind_tools(self, tools: Any, **_kwargs: Any) -> AIThatTriesToBuy:
        return self.model_copy(update={"offered": [tool.name for tool in tools]})

    def _generate(self, messages: list[BaseMessage], *_args: Any, **_kwargs: Any) -> ChatResult:
        role, answer = self._answer(messages)
        self.asked.append(role)
        other = sqlite3.connect(self.db_file, timeout=0.2)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        except sqlite3.OperationalError:
            self.busy.append(role)
        finally:
            other.close()
        if self.fails:
            raise RuntimeError("IA fora do ar")
        return ChatResult(generations=[ChatGeneration(message=answer)])

    def _answer(self, messages: list[BaseMessage]) -> tuple[str, AIMessage]:
        if ROUTE_TOOL.name in self.offered:
            choice = {"assigned_agent": "sales", "intent": "compra"}
            return "triagem", AIMessage("", tool_calls=[{"name": ROUTE_TOOL.name, "args": choice, "id": "r"}])
        if "Você confere respostas" in str(messages[0].content):
            return "conferente", AIMessage("OK")
        if "create_reservation" in self.offered and not any(isinstance(m, ToolMessage) for m in messages):
            asked = {
                "product_id": self.product_id, "fulfillment": "delivery", "quantity": 1, "customer_name": "Cliente Teste",
                "customer_phone": "11999990000", "payment_method": "pix",
            }
            return "ferramenta", AIMessage("", tool_calls=[{"name": "create_reservation", "args": asked, "id": "t"}])
        return "resposta", AIMessage("Pronto, sua reserva foi feita.")


@pytest.fixture
def store(test_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    # Hoje so o codigo reserva. Aqui a IA recebe a ferramenta para provar o caso mais dificil: gravar no meio da resposta
    monkeypatch.setattr(registry, "CODE_ONLY_TOOL_NAMES", frozenset())
    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db, settings=test_app.state.settings)
        yield test_app.state


def _talk(store: Any, text: str, **ai: Any) -> tuple[AIThatTriesToBuy, Any]:
    with store.db_manager.session_factory() as db:
        product = db.scalar(select(Product.id).where(Product.is_active).order_by(Product.id))
        llm = AIThatTriesToBuy(
            db_file=str(Path(store.db_manager.engine.url.database)), product_id=product, busy=[], asked=[], **ai
        )
        service = ChatService(
            settings=store.settings, rag_service=store.rag_service, llm=llm, use_configured_llm=False
        )
        reply = service.process_message(db, envelope=ChannelEnvelope(text=text, session_id="web-teste", channel="web"))
        # A segunda mensagem tambem: a conversa ja existe
        service.process_message(db, envelope=ChannelEnvelope(text=text, session_id="web-teste", channel="web"))
    return llm, reply


def test_nobody_waits_for_the_ai_to_buy(store: Any) -> None:
    llm, _reply = _talk(store, "Tem alguma novidade bonita para presente?")
    assert len(llm.asked) >= 4
    assert llm.busy == []


def test_a_tool_that_writes_does_not_hold_the_store(store: Any) -> None:
    llm, _reply = _talk(store, "Tem alguma novidade bonita para presente?")
    with store.db_manager.session_factory() as db:
        assert db.scalars(select(Reservation.id)).all(), llm.asked
    # A ferramenta gravou, e a IA ainda foi chamada depois
    assert llm.asked.index("ferramenta") < len(llm.asked) - 1
    assert llm.busy == []


def test_history_keeps_order_and_both_messages(store: Any) -> None:
    _talk(store, "Tem alguma novidade bonita para presente?")
    with store.db_manager.session_factory() as db:
        conversation = db.scalar(select(Conversation).where(Conversation.session_id == "web-teste"))
        saved = db.scalars(select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id)).all()
    assert [message.sender for message in saved] == ["user", "agent"] * 2
    # A hora e a de quando o cliente escreveu, e nao a de quando a IA terminou
    assert all(first.created_at < second.created_at for first, second in zip(saved, saved[1:]))


def test_a_refused_tool_lets_go_and_is_told_before_and_after(store: Any) -> None:
    """Horario ocupado: a ferramenta trava o banco para conferir e recusa."""
    slot = datetime.combine(now_brasilia().date() + timedelta(days=3), time(10))
    marks: list[int] = []
    with store.db_manager.session_factory() as db:
        ctx = ToolContext(
            db=db, rag_service=store.rag_service, session_id="x", settings=store.settings,
            before_action=lambda: marks.append(1),
        )
        args = {
            "scheduled_start": slot.isoformat(), "address": "Doca 1, nos fundos", "company_name": "Fornecedor",
            "driver_name": "Motorista", "item_quantity": "3 caixas", "supplier_email": "f@exemplo.com",
        }
        first, second = (
            execute_authorized_tool(agent_name="receiving_schedule", tool_name="schedule_delivery", tool_args=args, ctx=ctx)
            for _ in range(2)
        )
        assert first["ok"] and "conflict" in second["error"], (first, second)
        other = sqlite3.connect(store.db_manager.engine.url.database, timeout=0.2)
        other.execute("BEGIN IMMEDIATE")
        other.close()
        assert len(marks) == 3
        execute_authorized_tool(agent_name="sales", tool_name="search_products", tool_args={"query": "x"}, ctx=ctx)
        assert len(marks) == 3, "consulta nao e acao"


def test_a_refused_reservation_does_not_clash_with_another_conversation(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reserva vencida volta ao estoque, ainda falta produto, e outro cliente grava uma mensagem no meio."""
    with store.db_manager.session_factory() as db:
        product = db.scalar(select(Product.id).where(Product.is_active).order_by(Product.id))
        db.execute(
            update(Inventory).where(Inventory.product_id == product).values(quantity_available=1, quantity_reserved=1)
        )
        db.add(Reservation(
            reservation_code="RES-20260101-AAAAAA", product_id=product, quantity=1, status="active",
            expires_at=utc_now() - timedelta(minutes=5),
        ))
        db.commit()
    real = AIThatTriesToBuy._answer

    def asks_too_many(self: AIThatTriesToBuy, messages: list[BaseMessage]) -> tuple[str, AIMessage]:
        role, answer = real(self, messages)
        for call in answer.tool_calls:
            if call["name"] == "create_reservation":
                call["args"]["quantity"] = 5
        if role == "resposta":
            with store.db_manager.session_factory() as db:
                conversation = Conversation(session_id=f"outra-{len(self.asked)}", channel="web", status="active")
                db.add(conversation)
                db.flush()
                db.add(Message(conversation_id=conversation.id, sender="user", content="sou outro cliente"))
                db.commit()
        return role, answer

    monkeypatch.setattr(AIThatTriesToBuy, "_answer", asks_too_many)
    llm, reply = _talk(store, "Tem alguma novidade bonita para presente?")
    refused = [result for result in reply.tool_results if result["tool"] == "create_reservation"]
    assert refused and not refused[0]["ok"] and llm.busy == []
    with store.db_manager.session_factory() as db:
        conversation = db.scalar(select(Conversation).where(Conversation.session_id == "web-teste"))
        saved = db.scalars(select(Message).where(Message.conversation_id == conversation.id).order_by(Message.id)).all()
    assert [message.sender for message in saved] == ["user", "agent"] * 2


def test_the_message_survives_a_rollback_inside_a_tool_that_works(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outro aparelho cria o carrinho no mesmo instante: a ferramenta desfaz, tenta de novo e da certo."""
    real = operations_service.create_reservation_logic

    def undoes_first(db: Any, **values: Any) -> Any:
        db.flush()
        db.rollback()
        return real(db, **values)

    monkeypatch.setattr(operations_service, "create_reservation_logic", undoes_first)
    _talk(store, "Tem alguma novidade bonita para presente?")
    with store.db_manager.session_factory() as db:
        assert db.scalars(select(Reservation.id)).all()
        saved = db.scalars(select(Message).order_by(Message.id)).all()
    assert [message.sender for message in saved] == ["user", "agent"] * 2
