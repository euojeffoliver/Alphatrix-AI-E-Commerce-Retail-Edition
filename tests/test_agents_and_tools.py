"""Testes dos agentes especializados, grafo LangGraph, ferramentas e escalonamento humano."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.agents.graph import build_multi_agent_graph
from app.agents.state import AgentRuntime, AgentState
from app.database.models import Campaign, Candidate, Delivery, ExchangeRequest, HumanHandoff, Reservation
from app.rag.rag_service import RagService
from tests.seed_fixtures import login_admin_with_2fa, seed_database, seed_verified_order
from app.tools.registry import (
    MANDATORY_TOOL_NAMES,
    ToolContext,
    build_all_tools,
    execute_authorized_tool,
)
from tests.test_rag import DeterministicTokenEmbeddings, build_minimal_pdf


class FakeToolCallingChatModel(BaseChatModel):
    """Fake LLM that supports bind_tools + Orchestrator JSON + native LangChain Tool Calling."""

    @property
    def _llm_type(self) -> str:
        return "fake-tool-calling-chat"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "FakeToolCallingChatModel":
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        joined = "\n".join(str(m.content) for m in messages)

        # 1. Orchestrator classification prompt -> structured JSON
        if "Orchestrator Agent" in joined and "assigned_agent" in joined:
            payload = {
                "intent": "commercial_sales",
                "assigned_agent": "sales",
                "confidence": 0.95,
                "requires_human_handoff": False,
                "handoff_reason": None,
                "handoff_priority": "low",
            }
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content=json.dumps(payload)))]
            )

        # 2. If a ToolMessage already arrived, synthesize final answer from real tool output
        has_tool_result = any(isinstance(m, ToolMessage) for m in messages)
        if not has_tool_result:
            ai_with_call = AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_products",
                        "args": {"query": "Cafeteira", "limit": 3},
                        "id": "call_sales_search_1",
                    }
                ],
            )
            return ChatResult(generations=[ChatGeneration(message=ai_with_call)])

        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="Encontrei a Cafeteira Italiana 3 Xícaras (AKI-001) por R$ 46,50 em estoque!"
                    )
                )
            ]
        )


@pytest.fixture()
def multiagent_client(test_app: FastAPI) -> TestClient:
    """Cliente de teste com embeddings locais previsiveis e ChatService sem chamada externa."""
    rag_service = RagService(
        settings=test_app.state.settings,
        embeddings=DeterministicTokenEmbeddings(),
    )
    test_app.state.rag_service = rag_service
    test_app.state.chat_service = ChatService(
        settings=test_app.state.settings,
        rag_service=rag_service,
        use_configured_llm=False,
    )
    with TestClient(test_app) as client:
        with test_app.state.db_manager.session_factory() as session:
            seed_database(session)
        yield client


class TestToolRegistryAndBusinessInvariants:
    """Verify all 14 mandatory tools, agent RBAC permissions, and backend invariants."""

    def test_all_14_mandatory_tools_registered_and_rbac_enforced(
        self, test_app: FastAPI
    ) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as session:
                seed_database(session)
                ctx = ToolContext(
                    db=session,
                    rag_service=test_app.state.rag_service,
                    session_id="sec-test-1",
                )
                all_tools = build_all_tools(ctx)
                for name in MANDATORY_TOOL_NAMES:
                    assert name in all_tools, f"Missing mandatory tool: {name}"

                # Institutional agent MUST be denied add_to_cart & schedule_delivery
                denied = execute_authorized_tool(
                    agent_name="institutional",
                    tool_name="add_to_cart",
                    tool_args={"product_id": 1, "quantity": 1},
                    ctx=ctx,
                )
                assert denied["ok"] is False
                assert denied["error_code"] == "TOOL_PERMISSION_DENIED"

    def test_delivery_tool_enforces_exclusive_one_hour_intervals(
        self, test_app: FastAPI
    ) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as session:
                ctx = ToolContext(
                    db=session,
                    rag_service=test_app.state.rag_service,
                    session_id="delivery-rule-test",
                )

                # Agenda janela exclusiva de 2h: 14:00 - 16:00
                first = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="schedule_delivery",
                    tool_args={
                        "scheduled_start": "2026-12-20T14:00:00Z",
                        "company_name": "Distribuidora Alfa",
                        "driver_name": "Marcos Silva",
                        "item_quantity": "12 caixas",
                    },
                    ctx=ctx,
                )
                assert first["ok"] is True
                delivery_id = first["data"]["delivery_id"]

                # Mesmo horario 14:00 -> REJEITADO
                same = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="schedule_delivery",
                    tool_args={
                        "scheduled_start": "2026-12-20T14:00:00Z",
                        "company_name": "Transportadora Beta",
                        "driver_name": "Paulo Lima",
                    },
                    ctx=ctx,
                )
                assert same["ok"] is False
                assert "conflict" in same["error"].lower()

                # Sobreposicao dentro da janela de 2h (15:00) -> REJEITADO
                overlap = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="schedule_delivery",
                    tool_args={
                        "scheduled_start": "2026-12-20T15:00:00Z",
                        "company_name": "Transportadora Beta",
                        "driver_name": "Paulo Lima",
                    },
                    ctx=ctx,
                )
                assert overlap["ok"] is False

                # Exatamente 2h depois no mesmo dia (16:00 - 18:00) -> PERMITIDO
                next_slot = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="schedule_delivery",
                    tool_args={
                        "scheduled_start": "2026-12-20T16:00:00Z",
                        "company_name": "Transportadora Beta",
                        "driver_name": "Paulo Lima",
                        "item_quantity": "8 caixas",
                    },
                    ctx=ctx,
                )
                assert next_slot["ok"] is True

                # Reagendar #1 para horario ocupado 16:00 -> REJEITADO
                bad_resched = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="reschedule_delivery",
                    tool_args={
                        "delivery_id": delivery_id,
                        "new_scheduled_start": "2026-12-20T16:00:00Z",
                    },
                    ctx=ctx,
                )
                assert bad_resched["ok"] is False

                # Reagendar #1 para janela livre 10:00 -> PERMITIDO
                good_resched = execute_authorized_tool(
                    agent_name="delivery",
                    tool_name="reschedule_delivery",
                    tool_args={
                        "delivery_id": delivery_id,
                        "new_scheduled_start": "2026-12-20T10:00:00Z",
                    },
                    ctx=ctx,
                )
                assert good_resched["ok"] is True
                assert good_resched["data"]["status"] == "rescheduled"


class TestAllSpecializedAgentsAndLangGraph:
    """Validate Orchestrator routing and all 8 specialized agents + Human-in-the-Loop."""

    def test_sales_agent_downsell_max_two_alternatives_cart_and_reservation(
        self, multiagent_client: TestClient
    ) -> None:
        # 1. Out-of-stock AKI-010 -> Sales Agent triggers down-sell with max 2 alternatives
        oos_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Quero comprar o fone de ouvido AKI-010"},
        )
        assert oos_resp.status_code == 200
        oos_data = oos_resp.json()
        assert oos_data["assigned_agent"] == "sales"
        assert oos_data["agent_trace"] == ["orchestrator", "sales"]
        assert "indisponível" in oos_data["response"].lower()

        downsell_results = [
            t for t in oos_data["tool_results"] if t.get("tool") == "recommend_products"
        ]
        assert len(downsell_results) == 1
        assert downsell_results[0]["data"]["strategy"] == "downsell"
        assert len(downsell_results[0]["data"]["recommendations"]) <= 2

        # 2. Add available product AKI-001 to cart via Sales Agent
        session_id = oos_data["session_id"]
        cart_chat = multiagent_client.post(
            "/api/v1/chat/message",
            json={
                "session_id": session_id,
                "message": "Pode adicionar 2 unidades da cafeteira AKI-001 ao carrinho?",
            },
        )
        assert cart_chat.status_code == 200
        assert cart_chat.json()["assigned_agent"] == "sales"

        # Confirm item truly persisted in shopping cart
        cart_get = multiagent_client.get("/api/v1/cart")
        assert cart_get.status_code == 200
        assert cart_get.json()["total_items"] == 2

        # 3. Create operational reservation via Sales Agent (coletando nome, telefone e pagamento)
        resv_ask = multiagent_client.post(
            "/api/v1/chat/message",
            json={
                "session_id": session_id,
                "message": "Quero reservar 1 unidade da garrafa AKI-005",
            },
        )
        assert resv_ask.status_code == 200
        assert "telefone" in resv_ask.json()["response"].lower()

        resv_chat = multiagent_client.post(
            "/api/v1/chat/message",
            json={
                "session_id": session_id,
                "message": "Meu nome é João Silva, telefone 11999990000, pagamento no PIX",
            },
        )
        assert resv_chat.status_code == 200
        assert "RES-" in resv_chat.json()["response"]
        with multiagent_client.app.state.db_manager.session_factory() as session:
            assert session.scalar(select(Reservation)) is not None

    def test_product_and_inventory_agents_separate_sql_stock_from_faiss_rag(
        self, multiagent_client: TestClient
    ) -> None:
        # Index a PDF into FAISS as admin so Inventory Agent retrieves documentary RAG + SQL stock
        admin_login = login_admin_with_2fa(multiagent_client)
        assert admin_login.status_code == 200
        pdf_bytes = build_minimal_pdf(
            [
                "Manual Cafeteira AKI-001: Garantia oficial de 12 meses pela ALPHATRIX "
                "e alumínio polido de alta durabilidade."
            ]
        )
        up = multiagent_client.post(
            "/api/v1/admin/documents/upload",
            files={"file": ("manual_cafeteira.pdf", pdf_bytes, "application/pdf")},
            data={"category": "manuais"},
        )
        assert up.status_code == 201

        # Product Agent: technical specs & comparison
        prod_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Quero comparar especificações técnicas da cafeteira AKI-001"},
        )
        assert prod_resp.status_code == 200
        assert prod_resp.json()["agent_trace"] == ["orchestrator", "product"]
        assert "Alumínio polido" in prod_resp.json()["response"]

        # Inventory Agent: SQL operational stock + FAISS documentary RAG
        inv_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Qual o estoque da AKI-001 e o que diz o manual sobre garantia?"},
        )
        assert inv_resp.status_code == 200
        inv_data = inv_resp.json()
        assert inv_data["agent_trace"] == ["orchestrator", "inventory"]
        assert "Estoque Operacional" in inv_data["response"]
        assert len(inv_data["rag_sources"]) >= 1

    def test_delivery_exchange_recruitment_communication_institutional_and_handoff(
        self, multiagent_client: TestClient
    ) -> None:
        # 1. Delivery/Receiving Agent opens calendar + books 2h slot with Nota Fiscal reminder
        deliv_open = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Sou entregador e quero agendar recebimento de mercadoria para 2026-12-22"},
        )
        assert deliv_open.status_code == 200
        assert deliv_open.json()["agent_trace"] == ["orchestrator", "delivery"]
        assert deliv_open.json()["ui_widget"] == "receiving_calendar"
        assert "nota fiscal" in deliv_open.json()["response"].lower()

        cal_book = multiagent_client.post(
            "/api/v1/deliveries/schedule",
            json={
                "session_id": deliv_open.json()["session_id"],
                "target_date": "2026-12-22",
                "slot_time": "10:00",
                "company_name": "Distribuidora Alfa",
                "driver_name": "Carlos Pereira",
                "item_quantity": "15 caixas",
            },
        )
        assert cal_book.status_code == 200
        assert cal_book.json()["start_time"] == "10:00"
        assert cal_book.json()["end_time"] == "12:00"
        assert "setor responsável pelo recebimento" in cal_book.json()["confirmation_message"].lower()
        assert "nota fiscal" in cal_book.json()["confirmation_message"].lower()

        # Mesmo horario no mesmo dia -> conflito 422; 2h depois (12:00) -> permitido
        cal_conflict = multiagent_client.post(
            "/api/v1/deliveries/schedule",
            json={
                "target_date": "2026-12-22",
                "slot_time": "10:00",
                "company_name": "Outra Empresa",
                "driver_name": "Pedro Costa",
            },
        )
        assert cal_conflict.status_code == 422

        cal_next = multiagent_client.post(
            "/api/v1/deliveries/schedule",
            json={
                "target_date": "2026-12-22",
                "slot_time": "12:00",
                "company_name": "Outra Empresa",
                "driver_name": "Pedro Costa",
                "item_quantity": "6 caixas",
            },
        )
        assert cal_next.status_code == 200
        with multiagent_client.app.state.db_manager.session_factory() as session:
            assert session.scalar(select(Delivery)) is not None

        # 2. Exchange Agent collects order number, customer name & payment BEFORE escalating
        with multiagent_client.app.state.db_manager.session_factory() as session:
            seed_verified_order(
                session,
                order_number="4580",
                customer_name="Mariana Silva",
                customer_phone="11988887766",
                product_sku="AKI-001",
                payment_method="PIX",
            )
        ex_step1 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Quero solicitar troca de um produto"},
        )
        assert ex_step1.status_code == 200
        assert ex_step1.json()["agent_trace"] == ["orchestrator", "exchange"]
        assert ex_step1.json()["requires_human_handoff"] is False
        assert "número do pedido" in ex_step1.json()["response"].lower()

        ex_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={
                "session_id": ex_step1.json()["session_id"],
                "message": "Pedido 4580, meu nome é Mariana Silva, telefone 11988887766, paguei no PIX, cafeteira AKI-001 com defeito na alça, posso ir dia 20/12 às 14h.",
            },
        )
        assert ex_resp.status_code == 200
        ex_data = ex_resp.json()
        assert ex_data["agent_trace"] == ["orchestrator", "exchange", "human_handoff"]
        assert ex_data["requires_human_handoff"] is True
        assert ex_data["handoff_id"] is not None
        assert "EXC-" in ex_data["response"]
        assert "embalagem" in ex_data["response"].lower()
        assert "perícia" in ex_data["response"].lower()
        assert "nota fiscal" in ex_data["response"].lower()
        with multiagent_client.app.state.db_manager.session_factory() as session:
            assert session.scalar(select(ExchangeRequest)) is not None

        # 3. Recruitment Agent multi-turn pre-interview (name, age, stock/sales) -> DISC & Enneagram -> talent_bank
        rec_step1 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Olá, gostaria de saber sobre proposta de emprego na loja"},
        )
        assert rec_step1.status_code == 200
        assert rec_step1.json()["agent_trace"] == ["orchestrator", "recruitment"]
        assert "idade" in rec_step1.json()["response"].lower()

        rec_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={
                "session_id": rec_step1.json()["session_id"],
                "message": (
                    "Meu nome é Ana Oliveira, tenho 26 anos, e-mail ana.oliveira@example.com, "
                    "já trabalhei 2 anos com estoque e vendas, gosto de comunicação e atendimento ao cliente."
                ),
            },
        )
        assert rec_resp.status_code == 200
        rec_data = rec_resp.json()
        assert rec_data["agent_trace"] == ["orchestrator", "recruitment"]
        assert "DISC" in rec_data["response"]
        assert "Eneagrama" in rec_data["response"]
        assert "banco de talentos" in rec_data["response"].lower()
        assert "não estamos precisando" in rec_data["response"].lower()
        with multiagent_client.app.state.db_manager.session_factory() as session:
            cand = session.scalar(select(Candidate).where(Candidate.email == "ana.oliveira@example.com"))
            assert cand is not None
            assert cand.status == "talent_bank"

        # 4. Communication Agent prepares seasonal campaign without external dispatch
        comm_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Prepare uma campanha sazonal de Dia das Mães para nossos clientes"},
        )
        assert comm_resp.status_code == 200
        assert comm_resp.json()["agent_trace"] == ["orchestrator", "communication"]
        assert "Dia das Mães" in comm_resp.json()["response"]
        with multiagent_client.app.state.db_manager.session_factory() as session:
            camp = session.scalar(select(Campaign))
            assert camp is not None
            assert camp.status == "prepared"

        # 5. Institutional Agent answers hours, address, and Grupo Fidelidade
        inst_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Qual o horário de funcionamento, endereço e informações do Grupo Fidelidade?"},
        )
        assert inst_resp.status_code == 200
        assert inst_resp.json()["agent_trace"] == ["orchestrator", "institutional"]
        assert "Grupo Fidelidade" in inst_resp.json()["response"]

        # 6. Direct Human-in-the-Loop escalation + session history persistence + admin review
        esc_resp = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Quero fazer uma reclamação formal e falar com atendente humano agora!"},
        )
        assert esc_resp.status_code == 200
        esc_data = esc_resp.json()
        assert esc_data["agent_trace"] == ["orchestrator", "human_handoff"]
        assert esc_data["requires_human_handoff"] is True
        handoff_id = esc_data["handoff_id"]
        assert handoff_id is not None

        # Verify persisted session history
        hist_resp = multiagent_client.get(f"/api/v1/chat/sessions/{esc_data['session_id']}")
        assert hist_resp.status_code == 200
        assert hist_resp.json()["status"] == "escalated"
        assert len(hist_resp.json()["messages"]) == 2

        # Admin RBAC on handoffs management
        assert multiagent_client.get("/api/v1/admin/handoffs").status_code == 401
        assert login_admin_with_2fa(multiagent_client).status_code == 200
        list_h = multiagent_client.get("/api/v1/admin/handoffs")
        assert list_h.status_code == 200
        assert list_h.json()["total"] >= 2

        upd_h = multiagent_client.patch(
            f"/api/v1/admin/handoffs/{handoff_id}",
            json={
                "status": "resolved",
                "assigned_to": "Supervisor Carlos",
                "resolution_notes": "Cliente atendido por telefone e caso resolvido.",
            },
        )
        assert upd_h.status_code == 200
        assert upd_h.json()["status"] == "resolved"


class TestNativeLlmToolCallingAndCycleGuard:
    """Verify native LangChain Tool Calling loop and max_iterations cycle protection."""

    def test_native_llm_orchestrator_and_tool_calling_loop(self, test_app: FastAPI) -> None:
        rag_service = RagService(
            settings=test_app.state.settings,
            embeddings=DeterministicTokenEmbeddings(),
        )
        test_app.state.rag_service = rag_service
        test_app.state.chat_service = ChatService(
            settings=test_app.state.settings,
            rag_service=rag_service,
            llm=FakeToolCallingChatModel(),
        )

        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as session:
                seed_database(session)

            resp = client.post(
                "/api/v1/chat/message",
                json={"message": "Quanto custa a cafeteira inox?"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["agent_trace"] == ["orchestrator", "sales"]
            assert any(t.get("tool") == "search_products" and t.get("ok") for t in data["tool_results"])
            assert "AKI-001" in data["response"]

    def test_iteration_limit_guard_prevents_infinite_loops(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as session:
                ctx = ToolContext(
                    db=session,
                    rag_service=test_app.state.rag_service,
                    session_id="loop-guard-session",
                )
                graph = build_multi_agent_graph(AgentRuntime(tool_ctx=ctx, llm=None))
                state: AgentState = {
                    "session_id": "loop-guard-session",
                    "channel": "web_whatsapp_sim",
                    "messages": [],
                    "current_message": "Oi",
                    "modality": "text",
                    "media_context": {},
                    "agent_trace": [],
                    "tool_results": [],
                    "rag_context": [],
                    "iteration_count": 6,
                    "max_iterations": 6,
                }
                result = graph.invoke(state)
                assert result["requires_human_handoff"] is True
                assert result["agent_trace"] == ["orchestrator", "human_handoff"]
                assert session.scalar(select(HumanHandoff)) is not None

    def test_commercial_downsell_on_price_objection_and_closing_attempt(
        self, multiagent_client: TestClient
    ) -> None:
        # 1. Cliente consulta a Chaleira Eletrica (AKI-003, R$ 77,50)
        q1 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Quanto custa a Chaleira Elétrica AKI-003?"},
        )
        assert q1.status_code == 200
        sid = q1.json()["session_id"]

        # 2. Cliente recusa / acha caro -> down-sell automatico com opcoes mais baratas (< 77.50)
        q2 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"session_id": sid, "message": "Achei caro, não quero"},
        )
        assert q2.status_code == 200
        d2 = q2.json()
        assert d2["intent"] == "commercial_downsell"
        assert d2["agent_trace"] == ["orchestrator", "sales"]
        rec_tools = [t for t in d2["tool_results"] if t.get("tool") == "recommend_products"]
        assert len(rec_tools) == 1
        recs = rec_tools[0]["data"]["recommendations"]
        assert 1 <= len(recs) <= 2
        assert all(float(r["price"]) < 77.50 for r in recs)
        assert "**" not in d2["response"]

        # 3. Nova conversa: cliente consulta Cafeteira (AKI-001, R$ 46,50) e tenta encerrar
        c1 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Qual o preço da Cafeteira Italiana AKI-001?"},
        )
        assert c1.status_code == 200
        sid2 = c1.json()["session_id"]
        c2 = multiagent_client.post(
            "/api/v1/chat/message",
            json={"session_id": sid2, "message": "Obrigado, pode encerrar"},
        )
        assert c2.status_code == 200
        cd2 = c2.json()
        assert cd2["intent"] == "commercial_downsell"
        assert cd2["assigned_agent"] == "sales"
        recs2 = [
            t["data"]["recommendations"]
            for t in cd2["tool_results"]
            if t.get("tool") == "recommend_products"
        ][0]
        assert len(recs2) >= 1
        assert all(float(r["price"]) < 46.50 for r in recs2)

    def test_proactive_inactivity_downsell_after_two_minutes(
        self, multiagent_client: TestClient
    ) -> None:
        # Cliente consulta a Chaleira Eletrica (R$ 77,50) e para de responder
        first = multiagent_client.post(
            "/api/v1/chat/message",
            json={"message": "Vocês têm Chaleira Elétrica AKI-003?"},
        )
        assert first.status_code == 200
        sid = first.json()["session_id"]

        # Antes de 2 minutos (< 120s) nao dispara — mesmo tentando forjar idle_seconds=300 no cliente
        early = multiagent_client.post(
            "/api/v1/chat/inactivity-downsell",
            json={"session_id": sid, "idle_seconds": 60},
        )
        assert early.status_code == 200
        assert early.json()["triggered"] is False
        assert early.json()["reason"] == "idle_threshold_not_reached"

        forged = multiagent_client.post(
            "/api/v1/chat/inactivity-downsell",
            json={"session_id": sid, "idle_seconds": 300},
        )
        assert forged.status_code == 200
        assert forged.json()["triggered"] is False
        assert forged.json()["reason"] == "idle_threshold_not_reached"

        # Simula 125 segundos reais de silencio no banco (timestamp da ultima mensagem)
        from datetime import datetime, timedelta, timezone
        from app.database.models import Conversation, Message

        with multiagent_client.app.state.db_manager.session_factory() as db:
            conv = db.scalar(select(Conversation).where(Conversation.session_id == sid))
            assert conv is not None
            past = datetime.now(timezone.utc) - timedelta(seconds=125)
            for msg in db.scalars(select(Message).where(Message.conversation_id == conv.id)).all():
                msg.created_at = past
            db.commit()

        # Apos 2 minutos reais (120s) dispara oferta de produto parecido mais barato
        fired = multiagent_client.post(
            "/api/v1/chat/inactivity-downsell",
            json={"session_id": sid, "idle_seconds": 120},
        )
        assert fired.status_code == 200
        fdata = fired.json()
        assert fdata["triggered"] is True
        assert fdata["response"] is not None
        assert len(fdata["alternatives"]) >= 1
        assert all(float(a["price"]) < 77.50 for a in fdata["alternatives"])

        # Segunda chamada para o mesmo produto e idempotente (nao faz spam)
        dup = multiagent_client.post(
            "/api/v1/chat/inactivity-downsell",
            json={"session_id": sid, "idle_seconds": 240},
        )
        assert dup.status_code == 200
        assert dup.json()["triggered"] is False
        assert dup.json()["reason"] == "already_offered"

        # Historico da sessao persistiu a mensagem proativa
        hist = multiagent_client.get(f"/api/v1/chat/sessions/{sid}")
        assert hist.status_code == 200
        assert any(m["metadata_json"].get("proactive_downsell") for m in hist.json()["messages"])
