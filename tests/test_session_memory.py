"""Testes da memoria de curto prazo com TTL deslizante de 10 minutos e continuidade de contexto."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents.chat_service import ChatService
from app.agents.session_memory import InMemoryTTLSessionStore
from app.rag.rag_service import RagService
from tests.seed_fixtures import seed_database
from tests.test_rag import DeterministicTokenEmbeddings


class FakeClock:
    """Controllable monotonic clock for deterministic 10-minute TTL expiration tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestRedisLikeSessionMemoryStore:
    """Validate sliding 10-minute TTL, eviction, window cap, and working memory updates."""

    def test_sliding_10_minute_ttl_refreshes_and_expires(self) -> None:
        clock = FakeClock()
        store = InMemoryTTLSessionStore(ttl_seconds=600, max_messages=6, clock=clock)

        store.append_message("sess-1", sender="user", content="Oi, tem cafeteira?")
        snap1 = store.get_snapshot("sess-1")
        assert snap1 is not None
        assert snap1["ttl_remaining_seconds"] == 600
        assert snap1["message_count"] == 1

        # Advance 5 minutes (300s) -> still warm (300s remaining)
        clock.advance(300)
        snap2 = store.get_snapshot("sess-1")
        assert snap2 is not None
        assert snap2["ttl_remaining_seconds"] == 300

        # New message refreshes sliding TTL back to a full 10 minutes (600s)
        store.append_message("sess-1", sender="agent", content="Temos sim!", agent_name="sales")
        snap3 = store.get_snapshot("sess-1")
        assert snap3 is not None
        assert snap3["ttl_remaining_seconds"] == 600
        assert snap3["message_count"] == 2

        # Advance 601 seconds without activity -> expired and evicted
        clock.advance(601)
        assert store.get_snapshot("sess-1") is None
        assert store.active_session_count() == 0

    def test_max_messages_window_and_working_memory(self) -> None:
        store = InMemoryTTLSessionStore(ttl_seconds=600, max_messages=4)
        for idx in range(6):
            store.append_message("sess-cap", sender="user", content=f"msg-{idx}")

        store.update_working_memory(
            "sess-cap",
            last_agent="sales",
            last_intent="commercial_sales",
            entities_patch={"discussed_products": ["Cafeteira (AKI-COZ-001)"]},
        )

        snap = store.get_snapshot("sess-cap")
        assert snap is not None
        assert len(snap["messages"]) == 4
        assert [m["content"] for m in snap["messages"]] == ["msg-2", "msg-3", "msg-4", "msg-5"]
        assert snap["last_agent"] == "sales"
        assert "Cafeteira (AKI-COZ-001)" in snap["recent_entities"]["discussed_products"]


class TestMultiTurnContinuityAndHydration:
    """Validate follow-up routing continuity and SQL hydration within the 10-minute window."""

    def test_short_followup_stays_with_active_agent_and_hydrates_after_cache_reset(
        self, test_app: FastAPI
    ) -> None:
        rag = RagService(
            settings=test_app.state.settings,
            embeddings=DeterministicTokenEmbeddings(),
        )
        memory_store = InMemoryTTLSessionStore(ttl_seconds=600, max_messages=24)
        chat_service = ChatService(
            settings=test_app.state.settings,
            rag_service=rag,
            use_configured_llm=False,
            memory_store=memory_store,
        )
        test_app.state.rag_service = rag
        test_app.state.chat_service = chat_service

        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as session:
                seed_database(session)

            # Turn 1: Delivery inquiry routes to delivery agent and warms 10-min memory
            t1 = client.post(
                "/api/v1/chat/message",
                json={"message": "Quais horários de entrega livres para 2026-12-20?"},
            )
            assert t1.status_code == 200
            d1 = t1.json()
            assert d1["assigned_agent"] == "delivery"
            assert d1["memory_ttl_seconds"] is not None
            assert d1["memory_ttl_seconds"] > 500
            assert d1["memory_messages_count"] == 2
            sid = d1["session_id"]

            # Turn 2: Short ambiguous follow-up stays with active specialist ("delivery")
            t2 = client.post(
                "/api/v1/chat/message",
                json={"session_id": sid, "message": "sim, pode ser"},
            )
            assert t2.status_code == 200
            d2 = t2.json()
            assert d2["assigned_agent"] == "delivery"
            assert d2["memory_messages_count"] == 4

            # Simulate server reload clearing RAM cache -> hydrates recent turns from SQLite
            memory_store.clear()
            assert memory_store.get_snapshot(sid) is None

            t3 = client.post(
                "/api/v1/chat/message",
                json={"session_id": sid, "message": "beleza, obrigado"},
            )
            assert t3.status_code == 200
            d3 = t3.json()
            assert d3["assigned_agent"] == "delivery"
            # 4 hydrated messages + 2 new messages = 6
            assert d3["memory_messages_count"] == 6
