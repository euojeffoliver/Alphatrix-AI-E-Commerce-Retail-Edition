"""Testes completos para Wuzapi por setor, validacao de compra na troca e reservas avulsas com TTL/pagamento."""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.agents.exchange_agent import _extract_customer_name, _extract_exchange_reason
from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.base import utc_now
from app.database.models import ExchangeRequest, Order, Reservation
from app.main import create_app
from app.services.mercadopago_service import expire_unpaid_online_orders
from tests.seed_fixtures import (
    login_admin_with_2fa,
    unlock_mercadopago,
    register_customer_with_2fa,
    seed_database,
    seed_verified_order,
)


def _make_app(tmp_path: Path) -> FastAPI:
    data_dir = tmp_path / "resv_exch_data"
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
    return app


def test_wuzapi_sector_notifications_test_button_retry_and_br_ninth_digit(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    sent_messages: list[dict[str, Any]] = []
    state = {"session_logged_in": False, "fail_ninth_once": True}

    def wuzapi_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/session/status":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "Connected": True,
                        "LoggedIn": state["session_logged_in"],
                        "JID": "5511999990000@s.whatsapp.net" if state["session_logged_in"] else "",
                    }
                },
            )
        if path == "/session/connect":
            state["session_logged_in"] = True
            return httpx.Response(200, json={"code": 200})
        if path == "/chat/send/text":
            body = json.loads(request.content.decode("utf-8"))
            if not state["session_logged_in"]:
                return httpx.Response(500, json={"error": "not logged in"})
            if state["fail_ninth_once"] and body["Phone"] == "5511988887777":
                state["fail_ninth_once"] = False
                return httpx.Response(404, json={"error": "JID not registered on WhatsApp"})
            sent_messages.append(body)
            return httpx.Response(200, json={"code": 200, "data": {"Id": f"MSG-{len(sent_messages)}"}})
        return httpx.Response(200, json={"code": 200})

    app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-sec"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "sales_reservation",
                    "recipient_name": "Responsavel Vendas",
                    "whatsapp_phone": "(11) 98888-7777",
                },
            ).status_code
            == 201
        )

        # 1) Primeiro envio com sessao offline grava pending_retry e mostra erro detalhado
        first_test = client.post(
            "/api/v1/admin/integrations/recipients/test",
            json={"event_type": "sales_reservation"},
        )
        assert first_test.status_code == 200
        assert first_test.json()["total_sent"] == 0
        logs_res = client.get("/api/v1/admin/integrations/dispatch-logs").json()["items"]
        assert logs_res[0]["status"] == "pending_retry"
        assert "not logged in" in (logs_res[0]["error_message"] or "")

        # 2) Sessao pareia -> "Reenviar Pendentes" entrega usando fallback do 9o digito BR (12 digitos)
        state["session_logged_in"] = True
        retry_res = client.post("/api/v1/admin/integrations/dispatch-logs/retry")
        assert retry_res.status_code == 200
        assert retry_res.json()["sent"] == 1
        assert len(sent_messages) == 1
        assert sent_messages[0]["Phone"] == "551188887777"

        # 3) Botao "Testar Envio p/ Setores" confirma entrega direta ao numero cadastrado
        second_test = client.post(
            "/api/v1/admin/integrations/recipients/test",
            json={"event_type": "sales_reservation"},
        )
        assert second_test.status_code == 200
        assert second_test.json()["total_sent"] == 1


def test_exchange_requires_real_purchase_buyer_match_and_matching_item(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    sent_messages: list[dict[str, Any]] = []

    def wuzapi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/send/text":
            sent_messages.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 200, "data": {"Id": f"EX-{len(sent_messages)}"}})
        return httpx.Response(200, json={"data": {"Connected": True, "LoggedIn": True}})

    app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)
            seed_verified_order(
                db,
                order_number="AX-REAL-9001",
                customer_name="Camila Ferreira",
                customer_phone="11944443322",
                product_sku="AX-001",
                payment_method="PIX",
            )
            seed_verified_order(
                db,
                order_number="AX-CANC-9002",
                customer_name="Pedro Rocha",
                customer_phone="11911112222",
                product_sku="AX-001",
                payment_method="PIX",
                payment_status="failed",
                order_status="cancelled",
            )

        assert login_admin_with_2fa(client).status_code == 200
        client.put(
            "/api/v1/admin/integrations/wuzapi/config",
            json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-exch"},
        )
        client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "exchange",
                "recipient_name": "Setor Trocas",
                "whatsapp_phone": "(11) 97777-6666",
            },
        )
        client.post("/api/v1/auth/logout")

        # 1) Pedido inexistente e rejeitado sem abrir protocolo nem enviar WhatsApp
        fake_ord = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero trocar a cafeteira AX-001, pedido AX-FAKE-999, meu nome é Camila Ferreira, telefone 11944443322, PIX, defeito na tampa, amanhã às 14h"
            },
        )
        assert fake_ord.status_code == 200
        assert fake_ord.json()["requires_human_handoff"] is False
        assert "não encontramos o pedido" in fake_ord.json()["response"].lower()
        assert len(sent_messages) == 0

        # 2) Pedido cancelado/nao pago e rejeitado
        canc_ord = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero trocar a cafeteira AX-001, pedido AX-CANC-9002, meu nome é Pedro Rocha, telefone 11911112222, PIX, defeito na tampa, amanhã às 14h"
            },
        )
        assert canc_ord.status_code == 200
        assert canc_ord.json()["requires_human_handoff"] is False
        assert "cancelado" in canc_ord.json()["response"].lower()
        assert len(sent_messages) == 0

        # 3) Telefone de outro comprador para pedido real e rejeitado
        wrong_phone = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero trocar a cafeteira AX-001, pedido AX-REAL-9001, meu nome é Camila Ferreira, telefone 11900001111, PIX, defeito na tampa, amanhã às 14h"
            },
        )
        assert wrong_phone.status_code == 200
        assert wrong_phone.json()["requires_human_handoff"] is False
        assert "telefone" in wrong_phone.json()["response"].lower()
        assert len(sent_messages) == 0

        # 4) Produto que nao faz parte do pedido real e rejeitado
        wrong_prod = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero trocar a garrafa AX-005, pedido AX-REAL-9001, meu nome é Camila Ferreira, telefone 11944443322, PIX, vazando agua, amanhã às 14h"
            },
        )
        assert wrong_prod.status_code == 200
        assert wrong_prod.json()["requires_human_handoff"] is False
        assert "não faz parte do pedido" in wrong_prod.json()["response"].lower()
        assert len(sent_messages) == 0

        # 5) Dados reais conferem -> reconhece compra, cria protocolo e envia ao setor de trocas
        ok_ex = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero trocar a cafeteira AX-001, pedido AX-REAL-9001, meu nome é Camila Ferreira, telefone 11944443322, paguei no PIX, veio com defeito na tampa, vou amanhã às 14h"
            },
        )
        assert ok_ex.status_code == 200
        assert ok_ex.json()["requires_human_handoff"] is True
        assert "EXC-" in ok_ex.json()["response"]
        assert len(sent_messages) == 1
        assert "AX-REAL-9001" in sent_messages[0]["Body"]

        with app.state.db_manager.session_factory() as db:
            rows = db.scalars(select(ExchangeRequest)).all()
            assert len(rows) == 1
            assert rows[0].order_id is not None


def test_avulso_reservation_configurable_timeout_expiry_lookup_and_auth_online_payment(
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        # 1) Padrao do sistema e 30 minutos; admin consegue alterar para 7 minutos no painel
        cfg_before = client.get("/api/v1/store/config").json()
        assert cfg_before["reservation_ttl_minutes"] == 30

        assert login_admin_with_2fa(client).status_code == 200
        upd_ttl = client.put(
            "/api/v1/admin/store/reservation-timeout",
            json={"reservation_ttl_minutes": 7},
        )
        assert upd_ttl.status_code == 200
        assert upd_ttl.json()["reservation_ttl_minutes"] == 7

        # Restaura para 5 min e ativa Mercado Pago Sandbox para testar pagamento da reserva
        assert (
            client.put(
                "/api/v1/admin/store/reservation-timeout",
                json={"reservation_ttl_minutes": 5},
            ).status_code
            == 200
        )
        unlock_mercadopago(client)
        assert (
            client.post(
                "/api/v1/admin/integrations/mercadopago/connect-sandbox",
                json={"collector_email": "loja@alphatrix.local", "store_label": "ALPHATRIX"},
            ).status_code
            == 200
        )
        client.post("/api/v1/auth/logout")

        # 2) Visitante anonimo faz reserva avulsa SEM login -> estoque vendavel cai 1 unidade
        prod_before = client.get("/api/v1/products/AX-001").json()
        initial_sellable = prod_before["inventory"]["sellable_quantity"]

        resv1 = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AX-001 para receber em casa, meu nome é Rafael Costa, telefone 11933332211, pagamento PIX"
            },
        )
        assert resv1.status_code == 200
        r1_text = resv1.json()["response"]
        assert "RES-" in r1_text
        assert "5 minuto" in r1_text.lower()
        assert "/reservas/RES-" in r1_text
        sid = resv1.json()["session_id"]

        with app.state.db_manager.session_factory() as db:
            resv_row = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert resv_row is not None
            code1 = resv_row.reservation_code
            assert resv_row.status == "active"

        prod_after_reserve = client.get("/api/v1/products/AX-001").json()
        assert prod_after_reserve["inventory"]["sellable_quantity"] == initial_sellable - 1

        # 3) Visitante anonimo consulta sua reserva no chat e via rota /reservas/{code}
        consult_chat = client.post(
            "/api/v1/chat/message",
            json={"session_id": sid, "message": f"Consultar minha reserva {code1}"},
        )
        assert consult_chat.status_code == 200
        assert code1 in consult_chat.json()["response"]
        assert "ativa" in consult_chat.json()["response"].lower()

        page_anon = client.get(f"/reservas/{code1}")
        assert page_anon.status_code == 200
        assert "Entrar ou criar conta" in page_anon.text
        assert "11933332211" not in page_anon.text  # PII mascarada sem login

        # Pagar reserva sem login e estritamente bloqueado (401)
        assert client.post(f"/api/v1/reservations/{code1}/pay", json={}).status_code == 401

        # 4) Passam 5 minutos sem pagamento -> expira automaticamente e devolve a unidade ao estoque
        with app.state.db_manager.session_factory() as db:
            row = db.scalar(select(Reservation).where(Reservation.reservation_code == code1))
            assert row is not None
            row.expires_at = utc_now() - timedelta(minutes=6)
            db.commit()

        prod_after_expiry = client.get("/api/v1/products/AX-001").json()
        assert prod_after_expiry["inventory"]["sellable_quantity"] == initial_sellable

        consult_expired = client.post(
            "/api/v1/chat/message",
            json={"session_id": sid, "message": f"Consultar minha reserva {code1}"},
        )
        assert consult_expired.status_code == 200
        assert "expirou" in consult_expired.json()["response"].lower()

        # 5) Nova reserva avulsa sem login -> cliente cria/entra na conta -> paga online -> so confirma apos aprovado
        resv2 = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AX-001 para receber em casa, meu nome é Beatriz Santos, telefone 11922224455, pagamento PIX"
            },
        )
        assert resv2.status_code == 200
        with app.state.db_manager.session_factory() as db:
            row2 = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert row2 is not None
            code2 = row2.reservation_code

        assert client.get("/api/v1/products/AX-001").json()["inventory"]["sellable_quantity"] == initial_sellable - 1

        # Carrinho tambem exige conta para finalizar
        assert (
            client.post("/api/v1/cart/items", json={"product_id": prod_before["id"], "quantity": 1}).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/checkout",
                json={
                    "fulfillment_mode": "store_pickup",
                    "customer_name": "Anon",
                    "customer_phone": "11999998888",
                    "payment_method": "pickup_pix",
                },
            ).status_code
            == 401
        )
        assert "Entrar ou Criar Conta para Finalizar" in client.get("/checkout").text

        # Cliente cria conta nova + 2FA e paga a reserva code2 online
        reg_resp, verify_resp = register_customer_with_2fa(
            client,
            {
                "full_name": "Beatriz Santos",
                "email": "beatriz@alphatrix.local",
                "password": f"Bea!{secrets.token_hex(6)}9",
                "phone": "11922224455",
            },
        )
        assert reg_resp.status_code == 201
        assert verify_resp.status_code == 200

        pay_init = client.post(
            f"/api/v1/reservations/{code2}/pay",
            json={"customer_name": "Beatriz Santos", "customer_phone": "11922224455", "shipping_address": "Rua das Flores, 120, Centro, São Paulo - SP"},
        )
        assert pay_init.status_code == 200
        pdata = pay_init.json()
        ord_num = pdata["order_number"]
        assert pdata["order_status"] == "pending"
        assert pdata["payment_status"] == "pending"
        assert pdata["checkout_url"] == f"/pagamento-simulado/{ord_num}"

        # Antes do pagamento ser finalizado, reserva fica apenas 'converted' e pedido 'pending'
        with app.state.db_manager.session_factory() as db:
            r_mid = db.scalar(select(Reservation).where(Reservation.reservation_code == code2))
            o_mid = db.scalar(select(Order).where(Order.order_number == ord_num))
            assert r_mid is not None and r_mid.status == "converted"
            assert o_mid is not None and o_mid.status == "pending" and o_mid.payment_status == "pending"

        # Aprova pagamento no Mercado Pago Sandbox -> pedido confirmado e reserva concluida
        sim_ok = client.post(
            f"/api/v1/orders/{ord_num}/mercadopago/simulate",
            json={"decision": "approved", "payment_method": "pix"},
        )
        assert sim_ok.status_code == 200
        assert sim_ok.json()["payment_status"] == "paid"
        assert sim_ok.json()["order_status"] == "confirmed"

        with app.state.db_manager.session_factory() as db:
            r_done = db.scalar(select(Reservation).where(Reservation.reservation_code == code2))
            assert r_done is not None and r_done.status == "completed"
        assert client.get("/api/v1/products/AX-001").json()["inventory"]["sellable_quantity"] == initial_sellable - 1

        # 6) Nova reserva com pagamento recusado e nao refeito no prazo devolve a unidade ao estoque
        resv3 = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AX-001 para receber em casa, meu nome é Beatriz Santos, telefone 11922224455, pagamento PIX"
            },
        )
        assert resv3.status_code == 200
        with app.state.db_manager.session_factory() as db:
            row3 = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert row3 is not None
            code3 = row3.reservation_code
        pay3 = client.post(
            f"/api/v1/reservations/{code3}/pay",
            json={"customer_name": "Beatriz Santos", "customer_phone": "11922224455", "shipping_address": "Rua das Flores, 120, Centro, São Paulo - SP"},
        )
        assert pay3.status_code == 200
        ord3 = pay3.json()["order_number"]
        sim_rej = client.post(
            f"/api/v1/orders/{ord3}/mercadopago/simulate",
            json={"decision": "rejected", "payment_method": "pix"},
        )
        assert sim_rej.status_code == 200
        assert sim_rej.json()["payment_status"] == "pending"
        with app.state.db_manager.session_factory() as db:
            unpaid = db.scalar(select(Order).where(Order.order_number == ord3))
            unpaid.created_at = utc_now() - timedelta(hours=2)
            db.commit()
            assert expire_unpaid_online_orders(db, app.state.settings) == [ord3]
            r3_done = db.scalar(select(Reservation).where(Reservation.reservation_code == code3))
            assert r3_done is not None and r3_done.status == "expired"
        assert client.get("/api/v1/products/AX-001").json()["inventory"]["sellable_quantity"] == initial_sellable - 1


def test_customer_name_comes_without_the_verb() -> None:
    """O setor de trocas recebia "É Mariana Silva"."""
    for said, name in (
        ("Meu nome é Mariana Silva, telefone 11999998888", "Mariana Silva"), ("meu nome e João", "João"),
        ("Nome: Édson Lima", "Édson Lima"), ("nome Emanuel Souza", "Emanuel Souza"), ("sou o Pedro", "Pedro"),
    ):
        assert _extract_customer_name(said) == name


@pytest.mark.parametrize(
    "said",
    ["é a jarra, está pingando pelo bico", "ela veio trincada", "bom dia, tudo bem", "quarta às 10h", "sou cliente antigo"],
)
def test_a_phrase_is_not_the_customer_name(said: str) -> None:
    """ "É a jarra" entrava no lugar do nome certo, e a loja recusava a troca."""
    assert _extract_customer_name(said) is None


def test_a_known_name_only_changes_when_the_customer_says_so() -> None:
    assert _extract_customer_name("Maria Silva, 11999998888, pix") == "Maria Silva"
    assert _extract_customer_name("sou Maria Silva, paguei no pix") == "Maria Silva"
    assert _extract_customer_name("Garrafa Verde, veio quebrada", only_if_said=True) is None
    assert _extract_customer_name("na verdade meu nome é Ana Lima", only_if_said=True) == "Ana Lima"


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        ("Pedido AX-20260110-0A1B2C, nome Ana Lima, telefone 11999998888, paguei com PIX, a garrafa veio quebrada. Vou terça às 15h", "a garrafa veio quebrada"),
        ("a cafeteira de 1,5L parou, só acende a luz, paguei no pix", "a cafeteira de 1,5L parou, só acende a luz"),
        ("Pedido AX-1234 veio errado", "Pedido AX-1234 veio errado"),
        ("quero uma troca", None),
    ],
)
def test_the_reason_does_not_repeat_the_other_data(said: str, reason: str | None) -> None:
    assert _extract_exchange_reason(said) == reason
