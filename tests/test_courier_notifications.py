"""Testes de destinatarios entregadores (max 3), separacao no /admin e disparo exclusivo em vendas com entrega."""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.models import Reservation
from app.main import create_app
from tests.seed_fixtures import (
    login_admin_with_2fa,
    register_customer_with_2fa,
    seed_database,
    unlock_mercadopago,
    unlock_settings,
)


def _make_app(tmp_path: Path) -> tuple[FastAPI, list[dict[str, Any]]]:
    data_dir = tmp_path / "courier_data"
    settings = Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        database_url=f"sqlite:///{data_dir / 'app.db'}",
        redis_url=None,
        google_api_key=None,
        rate_limit_requests_per_minute=500,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
    )
    app = create_app(settings=settings)
    app.state.chat_service = ChatService(
        settings=app.state.settings,
        rag_service=app.state.rag_service,
        use_configured_llm=False,
    )
    sent_messages: list[dict[str, Any]] = []

    def wuzapi_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/session/status":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "Connected": True,
                        "LoggedIn": True,
                        "JID": "5511999990000@s.whatsapp.net",
                    }
                },
            )
        if path == "/chat/send/text":
            body = json.loads(request.content.decode("utf-8"))
            sent_messages.append(body)
            return httpx.Response(200, json={"code": 200, "data": {"Id": f"MSG-{len(sent_messages)}"}})
        return httpx.Response(200, json={"code": 200})

    app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)
    return app, sent_messages


def test_courier_max_three_limit_update_and_admin_section(tmp_path: Path) -> None:
    app, sent = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-courier"},
            ).status_code
            == 200
        )

        # Cadastra 3 entregadores (limite maximo)
        for idx, phone in enumerate(["11911110001", "11911110002", "11911110003"], start=1):
            resp = client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "courier",
                    "recipient_name": f"Entregador {idx}",
                    "whatsapp_phone": phone,
                },
            )
            assert resp.status_code == 201, resp.text

        # Reenviar um telefone ja cadastrado atualiza o nome em vez de bater no limite
        upd = client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "courier",
                "recipient_name": "Entregador 1 Atualizado",
                "whatsapp_phone": "11911110001",
            },
        )
        assert upd.status_code == 201
        assert upd.json()["recipient_name"] == "Entregador 1 Atualizado"

        # 4o entregador e bloqueado
        over = client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "courier",
                "recipient_name": "Entregador 4",
                "whatsapp_phone": "11911110004",
            },
        )
        assert over.status_code == 422
        assert "3 entregadores" in over.json()["error"]["message"]

        # Secao separada aparece no painel /admin
        admin_html = client.get("/admin").text
        assert 'id="couriers-section"' in admin_html
        assert 'data-ax-tab="entregadores"' in admin_html
        assert 'id="couriers-tbody"' in admin_html

        # Teste explicito do evento courier dispara apenas para entregadores
        test_res = client.post(
            "/api/v1/admin/integrations/recipients/test",
            json={"event_type": "courier"},
        )
        assert test_res.status_code == 200
        assert len(sent) == 3
        assert {m["Phone"] for m in sent} == {"5511911110001", "5511911110002", "5511911110003"}


def test_courier_message_only_on_completed_cart_delivery_not_pickup_or_reservation(tmp_path: Path) -> None:
    app, sent = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-courier"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "sales_reservation",
                    "recipient_name": "Vendas",
                    "whatsapp_phone": "11988887777",
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "courier",
                    "recipient_name": "Entregador Alpha",
                    "whatsapp_phone": "11977776666",
                },
            ).status_code
            == 201
        )

        # Ativa Mercado Pago sandbox local
        unlock_mercadopago(client)
        assert (
            client.post(
                "/api/v1/admin/integrations/mercadopago/connect-sandbox",
                json={"environment": "sandbox"},
            ).status_code
            == 200
        )

        # Cliente loga com 2FA
        reg_resp, verify_resp = register_customer_with_2fa(
            client,
            {
                "full_name": "Carlos Silva",
                "email": "carlos.courier@alphatrix.local",
                "password": f"Car!{secrets.token_hex(6)}9",
                "phone": "11966665555",
            },
        )
        assert reg_resp.status_code == 201
        assert verify_resp.status_code == 200

        prod = client.get("/api/v1/products/AX-001").json()

        # 1) Checkout retirada na loja -> NAO envia para entregador
        sent.clear()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200
        pickup_res = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Carlos Silva",
                "customer_phone": "11966665555",
                "payment_method": "pickup_pix",
            },
        )
        assert pickup_res.status_code == 201, pickup_res.text
        assert all(m["Phone"] != "5511977776666" for m in sent)
        assert any(m["Phone"] == "5511988887777" for m in sent)

        # 2) Reserva avulsa + pagamento MP aprovado -> NAO envia para entregador
        sent.clear()
        resv_chat = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AX-001 para receber em casa, meu nome é Carlos Silva, telefone 11966665555, pagamento PIX"
            },
        )
        assert resv_chat.status_code == 200
        with app.state.db_manager.session_factory() as db:
            r_row = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert r_row is not None
            r_code = r_row.reservation_code
        pay_resv = client.post(
            f"/api/v1/reservations/{r_code}/pay",
            json={"customer_name": "Carlos Silva", "customer_phone": "11966665555", "shipping_address": "Rua das Flores, 120, Centro, São Paulo - SP"},
        )
        assert pay_resv.status_code == 200
        ord_resv = pay_resv.json()["order_number"]
        assert (
            client.post(
                f"/api/v1/orders/{ord_resv}/mercadopago/simulate",
                json={"decision": "approved", "payment_method": "pix"},
            ).status_code
            == 200
        )
        assert all(m["Phone"] != "5511977776666" for m in sent)

        # O dono muda o endereco no painel: a proxima mensagem ja sai com o novo
        owner = TestClient(app)
        assert login_admin_with_2fa(owner).status_code == 200
        unlock_settings(owner)
        saved = owner.put(
            "/api/v1/admin/website/branding/identity",
            json={"store_name": "Loja Teste", "tagline": "Tudo para casa", "address": "Rua Nova da Loja, 500"},
        )
        assert saved.status_code == 200, saved.text

        def prepare(number: str) -> None:
            """A loja comeca a preparar: e so aqui que o entregador e chamado."""
            assert all(m["Phone"] != "5511977776666" for m in sent)
            changed = owner.patch(f"/api/v1/admin/orders/{number}/status", json={"status": "preparing"})
            assert changed.status_code == 200, changed.text

        # 3) Venda pelo carrinho com entrega (direto / sem MP) -> envia mensagem formatada ao entregador
        sent.clear()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 2}).status_code == 200
        direct_del = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Carlos Silva",
                "customer_phone": "11966665555",
                "shipping_address": "Rua das Flores, 123 - Centro, Sao Paulo",
                "delivery_receiver": "front_desk",
                "payment_method": "simulated_pix",
            },
        )
        assert direct_del.status_code == 201, direct_del.text
        order_direct = direct_del.json()["order_number"]
        prepare(order_direct)
        courier_msgs = [m for m in sent if m["Phone"] == "5511977776666"]
        staff_msgs = [m for m in sent if m["Phone"] == "5511988887777"]
        assert len(courier_msgs) == 1
        assert len(staff_msgs) == 1
        body = courier_msgs[0]["Body"]
        assert "\nPedido: Entrega Solicitada\n\nCliente: " in body
        assert "Cliente: Carlos Silva" in body and "Telefone: 11966665555" in body
        assert f"Código do Pedido: {order_direct}" in body
        assert "\n\nLocal de Retirada: Rua Nova da Loja, 500\nLocal de Entrega: Rua das Flores, 123 - Centro, Sao Paulo\n\n" in body
        assert "Observação: Pode deixar na portaria ou recepção\n\nAção: Retirar na loja e entregar ao cliente." in body
        assert "combinar o pagamento e a entrega" in staff_msgs[0]["Body"]

        # 4) Venda pelo carrinho com entrega via Mercado Pago -> o entregador so e chamado na preparacao
        sent.clear()
        prod2 = client.get("/api/v1/products/AX-002").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod2["id"], "quantity": 1}).status_code == 200
        mp_del = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Carlos Silva",
                "customer_phone": "11966665555",
                "shipping_address": "Av. Paulista, 1000 - Bela Vista, Sao Paulo",
                "payment_method": "mercadopago_sandbox",
            },
        )
        assert mp_del.status_code == 201, mp_del.text
        order_mp = mp_del.json()["order_number"]
        assert all(m["Phone"] != "5511977776666" for m in sent)

        assert (
            client.post(
                f"/api/v1/orders/{order_mp}/mercadopago/simulate",
                json={"decision": "approved", "payment_method": "pix"},
            ).status_code
            == 200
        )
        prepare(order_mp)
        mp_courier_msgs = [m for m in sent if m["Phone"] == "5511977776666"]
        assert len(mp_courier_msgs) == 1
        assert f"Pedido: {order_mp}" in mp_courier_msgs[0]["Body"]
        assert "Local de Entrega: Av. Paulista, 1000 - Bela Vista, Sao Paulo" in mp_courier_msgs[0]["Body"]
        # O entregador nunca ve o que foi comprado, quanto custou nem como foi pago
        for text, item in ((body, prod), (mp_courier_msgs[0]["Body"], prod2)):
            assert item["name"] not in text and item["sku"] not in text
            assert not re.search(r"R\$|pagamento|pago|pix|cart[aã]o|itens|total", text, re.IGNORECASE)


def test_courier_dispatch_does_not_fallback_to_store_whatsapp_when_empty(tmp_path: Path) -> None:
    app, sent = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-courier"},
            ).status_code
            == 200
        )
        reg_resp, verify_resp = register_customer_with_2fa(
            client,
            {
                "full_name": "Ana Empty",
                "email": "ana.empty@alphatrix.local",
                "password": f"Entregador!{secrets.token_hex(6)}9",
                "phone": "11955554444",
            },
        )
        assert reg_resp.status_code == 201
        assert verify_resp.status_code == 200

        prod = client.get("/api/v1/products/AX-001").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200
        res = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Ana Empty",
                "customer_phone": "11955554444",
                "shipping_address": "Rua Teste, 10",
                "payment_method": "simulated_pix",
            },
        )
        assert res.status_code == 201
        assert all("Local de Retirada:" not in m["Body"] for m in sent)
