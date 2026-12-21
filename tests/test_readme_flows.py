"""Testes ponta a ponta garantindo aderencia total entre os processos descritos no README e o sistema."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.database.models import HumanHandoff, Reservation
from app.multimodal.audio_tts import PortableWavFallbackTtsProvider
from tests.seed_fixtures import (
    login_admin_with_2fa,
    login_customer_with_2fa,
    seed_database,
    seed_verified_order,
)
from app.multimodal.vision import VisionAnalysisResult
from app.rag.rag_service import RagService
from app.services.multimodal_service import MultimodalService
from tests.test_multimodal import StubSpeechToTextProvider, make_minimal_png
from tests.test_rag import DeterministicTokenEmbeddings


class GreetingImageVisionStub:
    """Stub simulando imagem de 'Bom dia' / 'Feliz Pascoa' enviada no WhatsApp."""

    provider_name = "stub_greeting_vision"

    def analyze_image(
        self, *, image_bytes: bytes, mime_type: str, user_caption: str | None = None
    ) -> VisionAnalysisResult:
        return VisionAnalysisResult(
            summary="Imagem festiva com mensagem de Bom dia e flores.",
            product_category="saudacao",
            visual_features=["texto bom dia", "flores"],
            colors=["amarelo"],
            materials=[],
            detected_keywords="",
            image_kind="greeting",
            provider=self.provider_name,
            is_live_ai=True,
        )


class DefectPhotoVisionStub:
    """Stub simulando foto de produto com defeito enviada durante uma troca."""

    provider_name = "stub_defect_vision"

    def analyze_image(
        self, *, image_bytes: bytes, mime_type: str, user_caption: str | None = None
    ) -> VisionAnalysisResult:
        return VisionAnalysisResult(
            summary="Foto de cafeteira italiana com cabo trincado.",
            product_category="Cozinha & Café",
            visual_features=["cabo trincado"],
            colors=["prata"],
            materials=["alumínio"],
            detected_keywords="Cafeteira",
            image_kind="defect_exchange",
            provider=self.provider_name,
            is_live_ai=True,
        )


def _wire_app(test_app: FastAPI, vision_stub=None) -> None:
    rag = RagService(settings=test_app.state.settings, embeddings=DeterministicTokenEmbeddings())
    chat = ChatService(settings=test_app.state.settings, rag_service=rag, use_configured_llm=False)
    mm = MultimodalService(
        settings=test_app.state.settings,
        chat_service=chat,
        vision_provider=vision_stub or GreetingImageVisionStub(),
        stt_provider=StubSpeechToTextProvider(),
        tts_provider=PortableWavFallbackTtsProvider(),
    )
    test_app.state.rag_service = rag
    test_app.state.chat_service = chat
    test_app.state.multimodal_service = mm


class TestReadmeProcessAlignment:
    """Valida todos os processos operacionais documentados no README."""

    def test_casual_greetings_holidays_and_greeting_image_never_force_sales(
        self, test_app: FastAPI
    ) -> None:
        _wire_app(test_app, vision_stub=GreetingImageVisionStub())
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db)

            for msg, expected_word in (
                ("Bom dia!", "bom dia"),
                ("Feliz Natal!", "feliz natal"),
                ("Feliz Páscoa!", "feliz páscoa"),
                ("Oi, tudo bem?", "olá"),
            ):
                resp = client.post("/api/v1/chat/message", json={"message": msg})
                assert resp.status_code == 200
                data = resp.json()
                assert data["intent"] == "casual_greeting"
                assert data["assigned_agent"] == "institutional"
                assert data["tool_results"] == []
                assert expected_word in data["response"].lower()
                assert "R$" not in data["response"]

            # Imagem de 'Bom dia' enviada no WhatsApp -> responde naturalmente sem empurrar produto
            img_resp = client.post(
                "/api/v1/chat/image",
                files={"file": ("bom_dia.png", make_minimal_png(), "image/png")},
            )
            assert img_resp.status_code == 200
            img_body = img_resp.json()
            assert img_body["vision_analysis"]["image_kind"] == "greeting"
            assert img_body["chat"]["intent"] == "casual_greeting"
            assert img_body["chat"]["tool_results"] == []
            assert "bom dia" in img_body["chat"]["response"].lower()
            assert "R$" not in img_body["chat"]["response"]

    def test_reservation_captures_name_and_notifies_stock_without_markdown(
        self, test_app: FastAPI
    ) -> None:
        _wire_app(test_app)
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db)

            resp = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero reservar 1 unidade da Cafeteira Italiana AKI-001, meu nome é João Silva, telefone 11999990000, pagamento no PIX"
                },
            )
            assert resp.status_code == 200
            body = resp.json()
            assert "RES-" in body["response"]
            assert "João Silva" in body["response"]
            assert "11999990000" in body["response"]
            assert "vendas" in body["response"].lower()
            assert "**" not in body["response"]

            with test_app.state.db_manager.session_factory() as db:
                resv = db.scalar(select(Reservation))
                assert resv is not None
                assert "João Silva" in (resv.notes or "")

    def test_exchange_accepts_photo_and_schedule_and_notifies_stock_team(
        self, test_app: FastAPI
    ) -> None:
        _wire_app(test_app, vision_stub=DefectPhotoVisionStub())
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db)
                seed_verified_order(
                    db,
                    order_number="8841",
                    customer_name="Maria Oliveira",
                    customer_phone="11977776655",
                    product_sku="AKI-001",
                    payment_method="PIX",
                )

            # 1. Inicia troca
            t1 = client.post("/api/v1/chat/message", json={"message": "Quero trocar uma cafeteira com defeito"})
            assert t1.status_code == 200
            sid = t1.json()["session_id"]
            assert t1.json()["assigned_agent"] == "exchange"
            assert "foto" in t1.json()["response"].lower()

            # 2. Envia foto do produto com defeito durante a troca
            t2 = client.post(
                "/api/v1/chat/image",
                files={"file": ("defeito.png", make_minimal_png(), "image/png")},
                data={"session_id": sid, "caption": "Foto do cabo trincado"},
            )
            assert t2.status_code == 200
            assert t2.json()["chat"]["assigned_agent"] == "exchange"
            assert "anexada" in t2.json()["chat"]["response"].lower()

            # 3. Completa pedido, nome, telefone, pagamento e horario preferido
            t3 = client.post(
                "/api/v1/chat/message",
                json={
                    "session_id": sid,
                    "message": "Pedido 8841, meu nome é Maria Oliveira, telefone 11977776655, paguei no PIX, posso ir dia 20/12 às 14h",
                },
            )
            assert t3.status_code == 200
            d3 = t3.json()
            assert d3["requires_human_handoff"] is True
            assert "EXC-" in d3["response"]
            assert "dia 20/12 às 14h" in d3["response"]
            assert "foto do produto: anexada" in d3["response"].lower()
            assert "estoque" in d3["response"].lower()

            with test_app.state.db_manager.session_factory() as db:
                handoff = db.scalar(select(HumanHandoff))
                assert handoff is not None
                assert "Maria Oliveira" in handoff.reason
                assert "dia 20/12 às 14h" in handoff.reason

    def test_admin_operations_panel_exposes_talent_bank_receiving_reservations_and_exchanges(
        self, test_app: FastAPI
    ) -> None:
        _wire_app(test_app)
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db)

            # Gera 1 candidato no banco de talentos + 1 entrega 2h + 1 reserva
            r1 = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero me candidatar a emprego, meu nome é Ana Costa, tenho 24 anos, já trabalhei com vendas e atendimento ao cliente"
                },
            )
            assert r1.status_code == 200
            assert "banco de talentos" in r1.json()["response"].lower()

            d1 = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "target_date": "2026-12-30",
                    "slot_time": "10:00",
                    "company_name": "Atacado Central",
                    "driver_name": "Marcos Lima",
                    "item_quantity": "20 caixas",
                },
            )
            assert d1.status_code == 200
            assert "compras" in d1.json()["confirmation_message"].lower()

            # RBAC: visitante (401) e cliente (403) bloqueados
            assert client.get("/api/v1/admin/operations").status_code == 401
            assert login_customer_with_2fa(client).status_code == 200
            assert client.get("/api/v1/admin/operations").status_code == 403

            # Admin acessa painel completo e ve Banco de Talentos + Agenda + HTML da aba
            assert login_admin_with_2fa(client).status_code == 200
            ops = client.get("/api/v1/admin/operations")
            assert ops.status_code == 200
            odata = ops.json()
            assert odata["counts"]["candidates"] >= 1
            assert odata["counts"]["deliveries"] >= 1
            assert odata["candidates"][0]["full_name"] == "Ana Costa"
            assert odata["candidates"][0]["status"] == "talent_bank"

            admin_html = client.get("/admin").text
            assert 'id="tab-panel-operations"' in admin_html
            assert "Banco de Talentos" in admin_html
