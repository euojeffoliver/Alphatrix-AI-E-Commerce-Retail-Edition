"""Clique repetido, estoque disputado, dados de outra pessoa e copia do banco."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select

from app.agents.chat_service import ChatService
from app.database.models import Cart, Delivery, Inventory, Message, Product
from app.services import operations_service
from app.services.security import get_token_revocation_store
from scripts.backup_sqlite import create_wal_safe_backup, verify_backup_restore
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    login_admin_with_2fa,
    login_customer_with_2fa,
    register_customer_with_2fa,
    seed_database,
)


class TestConcurrencyAndIdempotencyRemediation:
    """Valida protecao contra race conditions (checkout, reservas, entregas) e Idempotency-Key."""

    def test_checkout_idempotency_key_returns_same_order_and_debits_once(
        self, seeded_client: TestClient
    ) -> None:
        cafeteira = seeded_client.get("/api/v1/products/AX-001").json()
        initial_stock = cafeteira["inventory"]["quantity_available"]

        assert login_customer_with_2fa(seeded_client).status_code == 200
        seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": cafeteira["id"], "quantity": 2},
        )

        idem_headers = {"Idempotency-Key": "chk-audit-idem-001"}
        payload = {
            "shipping_address": "Av. Paulista, 1000, São Paulo - SP",
            "payment_method": "simulated_pix",
        }
        first = seeded_client.post("/api/v1/checkout", json=payload, headers=idem_headers)
        second = seeded_client.post("/api/v1/checkout", json=payload, headers=idem_headers)

        assert first.status_code == 201
        assert second.status_code == 201
        assert first.json()["order_number"] == second.json()["order_number"]

        updated_inv = seeded_client.get(f"/api/v1/products/{cafeteira['id']}/inventory").json()
        assert updated_inv["quantity_available"] == initial_stock - 2

    def test_concurrent_checkouts_for_last_stock_never_oversell(self, test_app: FastAPI) -> None:
        with TestClient(test_app) as setup_client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db, settings=test_app.state.settings)
            chaleira = setup_client.get("/api/v1/products/AX-003").json()
            assert chaleira["inventory"]["quantity_available"] == 2

            # Cria 2 clientes distintos, cada um com 2 unidades do mesmo item (total pedido=4, estoque=2)
            tokens: list[str] = []
            for idx in range(2):
                email = f"comprador{idx}@example.com"
                reg, reg_verify = register_customer_with_2fa(
                    setup_client,
                    {
                        "email": email,
                        "password": "Cafezal@99",
                        "full_name": f"Comprador {idx}",
                    },
                )
                assert reg.status_code == 201
                assert reg_verify.status_code == 200
                token = setup_client.cookies["alphatrix_session"]
                tokens.append(token)
                add = setup_client.post(
                    "/api/v1/cart/items",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"product_id": chaleira["id"], "quantity": 2},
                )
                assert add.status_code == 200
                setup_client.cookies.clear()

            def _do_checkout(bearer: str) -> int:
                with TestClient(test_app) as c:
                    resp = c.post(
                        "/api/v1/checkout",
                        headers={"Authorization": f"Bearer {bearer}"},
                        json={
                            "shipping_address": "Rua das Flores, 123, São Paulo - SP",
                            "payment_method": "simulated_pix",
                        },
                    )
                    return resp.status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = sorted(pool.map(_do_checkout, tokens))

            assert statuses == [201, 422]
            inv_after = setup_client.get(f"/api/v1/products/{chaleira['id']}/inventory").json()
            assert inv_after["quantity_available"] == 0

    def test_concurrent_reservations_cannot_exceed_available_stock(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db, settings=test_app.state.settings)
                prod = db.scalar(select(Product).where(Product.sku == "AX-003"))
                assert prod is not None
                product_id = prod.id

            def _try_reserve(_idx: int) -> bool:
                with test_app.state.db_manager.session_factory() as db:
                    try:
                        operations_service.create_reservation_logic(
                            db, product_id=product_id, quantity=2
                        )
                        return True
                    except Exception:
                        return False

            with ThreadPoolExecutor(max_workers=3) as pool:
                results = list(pool.map(_try_reserve, range(3)))

            assert results.count(True) == 1
            with test_app.state.db_manager.session_factory() as db:
                inv = db.scalar(select(Inventory).where(Inventory.product_id == product_id))
                assert inv is not None
                assert inv.quantity_reserved == 2
                assert inv.quantity_reserved <= inv.quantity_available

    def test_concurrent_delivery_schedule_prevents_double_booking(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db, settings=test_app.state.settings)

            def _book(idx: int) -> int:
                with TestClient(test_app) as c:
                    resp = c.post(
                        "/api/v1/deliveries/schedule",
                        json={
                            "target_date": "2026-12-28",
                            "slot_time": "10:00",
                            "company_name": f"Transportadora {idx}",
                            "driver_name": f"Motorista {idx}",
                        },
                    )
                    return resp.status_code

            with ThreadPoolExecutor(max_workers=3) as pool:
                statuses = sorted(pool.map(_book, range(3)))

            assert statuses == [200, 422, 422]
            with test_app.state.db_manager.session_factory() as db:
                rows = db.scalars(
                    select(Delivery).where(
                        Delivery.scheduled_start == datetime(2026, 12, 28, 10, 0, tzinfo=timezone.utc)
                    )
                ).all()
                assert len(rows) == 1


class TestClientTrustPiiBolaAndPersistenceRemediation:
    """Valida correcoes de confianca no cliente, PII, BOLA, revogacao em SQL e backup WAL."""

    def test_public_delivery_slots_hides_pii_and_schedule_enforces_session_bola(
        self, test_app: FastAPI
    ) -> None:
        test_app.state.chat_service = ChatService(
            settings=test_app.state.settings,
            rag_service=test_app.state.rag_service,
            use_configured_llm=False,
        )
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db, settings=test_app.state.settings)

            # Agenda um recebimento com dados sensiveis de fornecedor/motorista
            booked = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "target_date": "2026-12-29",
                    "slot_time": "14:00",
                    "company_name": "Fornecedor Confidencial LTDA",
                    "driver_name": "Roberto Privado",
                    "item_quantity": "30 caixas",
                },
            )
            assert booked.status_code == 200

            # GET publico de slots NAO pode vazar notes nem delivery_id
            slots_resp = client.get("/api/v1/deliveries/slots", params={"date": "2026-12-29"})
            assert slots_resp.status_code == 200
            raw_text = slots_resp.text
            assert "Fornecedor Confidencial" not in raw_text
            assert "Roberto Privado" not in raw_text
            for occ in slots_resp.json()["occupied_slots"]:
                assert "notes" not in occ
                assert "delivery_id" not in occ

            # Cliente autenticado inicia conversa privada
            login = login_customer_with_2fa(client)
            bearer = login.json()["access_token"]
            msg = client.post(
                "/api/v1/chat/message",
                headers={"Authorization": f"Bearer {bearer}"},
                json={"message": "Quanto custa a AX-001?"},
            )
            private_sid = msg.json()["session_id"]
            client.post("/api/v1/auth/logout")

            # Visitante anonimo tentando injetar agendamento na sessao privada -> 403 Forbidden
            bola = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "session_id": private_sid,
                    "target_date": "2026-12-29",
                    "slot_time": "16:00",
                    "company_name": "Atacante SA",
                    "driver_name": "Intruso",
                },
            )
            assert bola.status_code == 403

            # Admin (sem Customer vinculado) tambem tem sessao protegida em /inactivity-downsell
            admin_login = login_admin_with_2fa(client)
            admin_token = admin_login.json()["access_token"]
            admin_chat = client.post(
                "/api/v1/chat/message",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"message": "Quanto custa a AX-003?"},
            )
            admin_sid = admin_chat.json()["session_id"]
            client.post("/api/v1/auth/logout")

            inactivity_bola = client.post(
                "/api/v1/chat/inactivity-downsell",
                json={"session_id": admin_sid, "idle_seconds": 300},
            )
            assert inactivity_bola.status_code == 403

    def test_chat_message_ignores_spoofed_modality_and_admin_login_hides_password(
        self, test_app: FastAPI
    ) -> None:
        test_app.state.chat_service = ChatService(
            settings=test_app.state.settings,
            rag_service=test_app.state.rag_service,
            use_configured_llm=False,
        )
        with TestClient(test_app) as client:
            with test_app.state.db_manager.session_factory() as db:
                seed_database(db, settings=test_app.state.settings)

            # /admin/login nao pode mais expor senha ou email admin no HTML
            admin_login_html = client.get("/admin/login").text
            assert TEST_ADMIN_PASSWORD not in admin_login_html
            assert TEST_ADMIN_EMAIL not in admin_login_html

            # CSRF bloqueia Origin: null em mutacoes
            null_origin = client.post(
                "/api/v1/cart/items",
                headers={"Origin": "null"},
                json={"product_id": 1, "quantity": 1},
            )
            assert null_origin.status_code == 403
            assert null_origin.json()["error"]["code"] == "CSRF_ORIGIN_MISMATCH"

            # Spoofing de modality/media_context em /chat/message e descartado
            spoof = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Oi",
                    "modality": "image",
                    "media_context": {"detected_keywords": "INJECTED_VISION"},
                },
            )
            assert spoof.status_code == 200
            with test_app.state.db_manager.session_factory() as db:
                user_msg = db.scalar(select(Message).where(Message.sender == "user").order_by(Message.id.desc()))
                assert user_msg is not None
                assert user_msg.modality == "text"
                assert user_msg.metadata_json == {}

    def test_token_revocation_persists_in_sql_after_memory_cache_clear(
        self, seeded_client: TestClient
    ) -> None:
        login = login_customer_with_2fa(seeded_client)
        bearer = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {bearer}"}

        assert seeded_client.get("/api/v1/auth/me", headers=headers).status_code == 200
        assert seeded_client.post("/api/v1/auth/logout", headers=headers).status_code == 200

        # Simula restart do processo / segundo worker limpando o cache em RAM
        get_token_revocation_store().clear()

        # Token continua revogado via tabela SQL `revoked_tokens`
        assert seeded_client.get("/api/v1/auth/me", headers=headers).status_code == 401

    @pytest.mark.sqlite_only
    def test_db_indexes_readonly_home_offset_bound_and_wal_backup_restore(
        self, seeded_client: TestClient, tmp_path: Path
    ) -> None:
        # GET / nao cria linhas vazias na tabela carts
        assert seeded_client.get("/").status_code == 200
        with seeded_client.app.state.db_manager.session_factory() as db:
            assert len(db.scalars(select(Cart)).all()) == 0

        # Offset acima do limite (1000) e rejeitado com 422
        assert seeded_client.get("/api/v1/products", params={"offset": 5000}).status_code == 422

        # Novos indices de FK e compostos existem no schema real
        insp = inspect(seeded_client.app.state.db_manager.engine)
        doc_indexes = {idx["name"] for idx in insp.get_indexes("documents")}
        order_indexes = {idx["name"] for idx in insp.get_indexes("orders")}
        msg_indexes = {idx["name"] for idx in insp.get_indexes("messages")}
        deliv_indexes = {idx["name"] for idx in insp.get_indexes("deliveries")}
        assert "ix_documents_uploaded_by_user_id" in doc_indexes
        assert "ix_orders_cart_id" in order_indexes
        assert "ix_messages_conv_created" in msg_indexes
        assert "uq_deliveries_active_slot_start" in deliv_indexes

        # Backup WAL-safe e teste automatizado de restauracao
        db_file = Path(seeded_client.app.state.settings.resolved_data_dir) / "test_alphatrix.db"
        backup_file = create_wal_safe_backup(db_file, tmp_path / "backups")
        report = verify_backup_restore(backup_file)
        assert report["integrity_check"] == "ok"
        assert report["products_count"] == 10
        assert report["users_count"] == 2
