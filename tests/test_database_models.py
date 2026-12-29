"""Testes de modelagem ORM, relacionamentos, restricoes e seed idempotente."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from app.database.models import (
    Campaign,
    Candidate,
    Conversation,
    Customer,
    Delivery,
    Document,
    ExchangeRequest,
    HumanHandoff,
    Message,
    Product,
    Reservation,
)
from tests.seed_fixtures import seed_database

EXPECTED_TABLES = {
    "users",
    "customers",
    "categories",
    "products",
    "inventory",
    "carts",
    "cart_items",
    "orders",
    "order_items",
    "reservations",
    "deliveries",
    "exchange_requests",
    "candidates",
    "campaigns",
    "conversations",
    "messages",
    "human_handoffs",
    "documents",
}


class TestDatabaseSchemaAndSeed:
    """As tabelas nascem completas, e carregar os exemplos duas vezes nao duplica nada."""

    def test_all_18_entities_are_created_in_sqlite(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            inspector = inspect(test_app.state.db_manager.engine)
            created_tables = set(inspector.get_table_names())

        assert EXPECTED_TABLES.issubset(created_tables)
        assert len(EXPECTED_TABLES) == 18

    def test_seed_database_is_idempotent(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as session:
                first_run = seed_database(session, settings=test_app.state.settings)
                second_run = seed_database(session, settings=test_app.state.settings)

        assert first_run["created_users"] == 2
        assert first_run["created_categories"] == 5
        assert first_run["created_products"] == 10
        assert second_run == {
            "created_users": 0,
            "created_categories": 0,
            "created_products": 0,
        }

    def test_operational_and_ai_ecosystem_entities_persist_cleanly(
        self, test_app: FastAPI
    ) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as session:
                seed_database(session, settings=test_app.state.settings)
                product = session.scalar(select(Product).where(Product.sku == "AX-001"))
                customer = session.scalar(select(Customer))
                assert product is not None and product.inventory is not None
                assert customer is not None

                # Operational inventory sellable quantity calculation
                product.inventory.quantity_reserved = 2
                assert product.inventory.sellable_quantity == product.inventory.quantity_available - 2

                now = datetime.now(timezone.utc)
                reservation = Reservation(
                    reservation_code="RES-2026-001",
                    product_id=product.id,
                    customer_id=customer.id,
                    quantity=2,
                    expires_at=now + timedelta(hours=24),
                )
                delivery = Delivery(
                    customer_id=customer.id,
                    scheduled_start=now + timedelta(days=1),
                    scheduled_end=now + timedelta(days=1, hours=1),
                    address="Av. Paulista, 1000",
                )
                exchange = ExchangeRequest(
                    protocol="EXC-2026-001",
                    product_id=product.id,
                    customer_id=customer.id,
                    reason="Defeito de fabricação",
                    defect_description="Botão liga/desliga não aciona.",
                )
                candidate = Candidate(
                    full_name="Lucas Andrade",
                    email="lucas@example.com",
                    position_applied="Consultor Comercial",
                )
                campaign = Campaign(
                    title="Campanha Dia das Mães ALPHATRIX",
                    season_or_event="Dia das Mães",
                    message_template="Olá {nome}, confira nossas ofertas especiais!",
                )
                conversation = Conversation(
                    session_id="wa-sim-session-001",
                    channel="web_whatsapp_sim",
                    customer_id=customer.id,
                    current_agent="orchestrator",
                )
                session.add_all([reservation, delivery, exchange, candidate, campaign, conversation])
                session.flush()

                msg = Message(
                    conversation_id=conversation.id,
                    sender="user",
                    modality="text",
                    content="Quero verificar o estoque da cafeteira inox.",
                )
                handoff = HumanHandoff(
                    conversation_id=conversation.id,
                    customer_id=customer.id,
                    reason="Solicitação de exceção comercial",
                    priority="high",
                    context_summary="Cliente solicitou condição especial para compra em atacado.",
                )
                doc = Document(
                    filename="catalogo_alphatrix_2026.pdf",
                    original_filename="Catálogo ALPHATRIX 2026.pdf",
                    file_hash="a" * 64,
                    file_path="data/documents/catalogo_alphatrix_2026.pdf",
                    file_size_bytes=204800,
                    page_count=12,
                    chunk_count=48,
                    category="catalog",
                    status="indexed",
                )
                session.add_all([msg, handoff, doc])
                session.commit()

                assert session.scalar(select(Reservation).where(Reservation.reservation_code == "RES-2026-001")) is not None
                assert session.scalar(select(Delivery)) is not None
                assert session.scalar(select(ExchangeRequest).where(ExchangeRequest.protocol == "EXC-2026-001")) is not None
                assert session.scalar(select(Candidate).where(Candidate.email == "lucas@example.com")) is not None
                assert session.scalar(select(Campaign)) is not None
                assert len(conversation.messages) == 1
                assert len(conversation.human_handoffs) == 1
                assert session.scalar(select(Document).where(Document.file_hash == "a" * 64)) is not None
