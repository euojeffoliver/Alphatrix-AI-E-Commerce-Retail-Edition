"""Testes de integracao Mercado Pago OAuth2 PKCE, Sandbox Checkout Pro, Webhooks."""

from __future__ import annotations

from datetime import timedelta
import hashlib
import hmac
import json
from pathlib import Path
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
from sqlalchemy import select

from app.config import Settings
from app.database.base import utc_now
from app.database.models import AuditLog, MercadoPagoConnection, Order
from app.main import create_app
from app.services.mercadopago_service import expire_unpaid_online_orders
from tests.seed_fixtures import (
    FakeRedisLockoutClient,
    login_admin_with_2fa,
    unlock_mercadopago,
    login_customer_with_2fa,
    seed_database,
)


def _make_mp_app(
    tmp_path: Path,
    *,
    app_env: str = "testing",
    with_oauth: bool = False,
    webhook_secret: str | None = None,
):
    data_dir = tmp_path / f"mp_data_{secrets.token_hex(4)}"
    settings = Settings(
        _env_file=None,
        app_env=app_env,
        debug=True,
        secret_key=f"mp-test-secret-{secrets.token_hex(24)}",
        database_url=f"sqlite:///{(data_dir / 'mp_test.db').resolve()}",
        redis_url=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
        google_api_key=SecretStr("test-google-key-placeholder"),
        mercadopago_client_id="MP-APP-998877" if with_oauth else None,
        mercadopago_client_secret=SecretStr("mp-client-secret-xyz") if with_oauth else None,
        mercadopago_webhook_secret=SecretStr(webhook_secret) if webhook_secret else None,
        rate_limit_requests_per_minute=500,
    )
    app = create_app(settings)
    if app_env == "production":
        app.state.redis_client = FakeRedisLockoutClient()
    return app, settings


def _mp_signature(data_id: str, req_id: str, ts: str, secret: str) -> str:
    manifest = f"id:{data_id.lower()};request-id:{req_id};ts:{ts};"
    digest = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ts={ts},v1={digest}"


def test_mercadopago_oauth2_pkce_linking_sandbox_preference_and_webhook_hmac(tmp_path: Path) -> None:
    webhook_secret = "mp-webhook-secret-2026"
    app, settings = _make_mp_app(tmp_path, with_oauth=True, webhook_secret=webhook_secret)
    mp_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def mp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        mp_calls.append((request.method, str(request.url), body))
        url_str = str(request.url)

        if url_str.endswith("/oauth/token"):
            assert body is not None
            assert body["grant_type"] == "authorization_code"
            assert body["code"] == "TG-LOJISTA-CODE-001"
            assert len(body["code_verifier"]) >= 40
            return httpx.Response(
                200,
                json={
                    "access_token": "TEST-OAUTH-SELLER-TOKEN-SECRET",
                    "refresh_token": "TG-REFRESH-999",
                    "expires_in": 15552000,
                    "user_id": 77112233,
                    "public_key": "TEST-PK-LOJISTA-123",
                    "live_mode": False,
                },
            )
        if url_str.endswith("/users/me"):
            return httpx.Response(
                200,
                json={
                    "id": 77112233,
                    "email": "lojista.cliente@sualoja.com.br",
                    "nickname": "LOJA_PARCEIRA_MP",
                },
            )
        if url_str.endswith("/checkout/preferences"):
            assert body is not None
            return httpx.Response(
                201,
                json={
                    "id": "pref_sbx_001",
                    "sandbox_init_point": "https://sandbox.mercadopago.com.br/checkout/v1/redirect?pref_id=pref_sbx_001",
                    "init_point": "https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=pref_sbx_001",
                },
            )
        if "/v1/payments/99887766" in url_str:
            ext_ref = getattr(app.state, "expected_ext_ref", "")
            return httpx.Response(
                200,
                json={
                    "id": 99887766,
                    "status": "approved",
                    "status_detail": "accredited",
                    "payment_method_id": "pix",
                    "external_reference": ext_ref,
                    "collector_id": 77112233,
                    "transaction_amount": getattr(app.state, "expected_total", 0),
                    "currency_id": "BRL",
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    wuzapi_sent: list[dict[str, Any]] = []

    def wuzapi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chat/send/text"):
            wuzapi_sent.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"success": True, "Id": "WA-MP-001"})
        return httpx.Response(200, json={"ok": True})

    app.state.mercadopago_http_transport = httpx.MockTransport(mp_handler)
    app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        # A pagina antiga de conexao saiu: tudo fica em Integracoes, Mercado Pago
        assert client.get("/conectar-pagamentos").status_code == 404
        assert client.get("/api/v1/admin/integrations/mercadopago/authorize").status_code == 401

        # Loga admin e pede a autorizacao
        assert login_admin_with_2fa(client).status_code == 200
        # Configura Wuzapi e destinatario de vendas para validar disparo apos webhook aprovado
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-wa-mp-001"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/v1/admin/integrations/recipients",
                json={"event_type": "sales_reservation", "recipient_name": "Equipe Vendas", "whatsapp_phone": "5511988887777"},
            ).status_code
            == 201
        )

        unlock_mercadopago(client)
        auth_res = client.get(
            "/api/v1/admin/integrations/mercadopago/authorize?return_to=/admin&sandbox=true"
        )
        assert auth_res.status_code == 200
        auth_url = auth_res.json()["authorize_url"]
        parsed_auth = urlparse(auth_url)
        qs = parse_qs(parsed_auth.query)
        assert parsed_auth.netloc == "auth.mercadopago.com"
        assert qs["client_id"] == ["MP-APP-998877"]
        assert qs["code_challenge_method"] == ["S256"]
        assert qs["platform_id"] == ["mp"]
        state_val = qs["state"][0]

        # Callback com state adulterado e rejeitado
        bad_cb = client.get(
            "/api/v1/admin/integrations/mercadopago/callback",
            params={"code": "TG-LOJISTA-CODE-001", "state": "forged-state"},
        )
        assert bad_cb.status_code == 403

        # Callback valido vincula a conta do cliente com criptografia e redireciona
        cb_res = client.get(
            "/api/v1/admin/integrations/mercadopago/callback",
            params={"code": "TG-LOJISTA-CODE-001", "state": state_val},
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert cb_res.status_code == 302
        assert cb_res.headers["location"].startswith("/admin?tab=integrations&mp=connected")

        with app.state.db_manager.session_factory() as db:
            conn_row = db.scalar(
                select(MercadoPagoConnection).where(MercadoPagoConnection.is_active.is_(True))
            )
            assert conn_row is not None
            assert conn_row.connection_mode == "oauth_sandbox"
            assert conn_row.collector_email == "lojista.cliente@sualoja.com.br"
            assert "TEST-OAUTH-SELLER-TOKEN-SECRET" not in conn_row.access_token_enc

        # Comprador loga, ve o bloco Mercado Pago Sandbox desbloqueado em /checkout e faz pedido
        assert login_customer_with_2fa(client).status_code == 200
        chk_html = client.get("/checkout").text
        assert 'id="mp-checkout-form"' in chk_html
        assert "MODO SANDBOX — TESTE" in chk_html
        assert 'id="checkout-form"' in chk_html

        prod_res = client.get("/api/v1/products/cafeteira-italiana-3-xicaras")
        pid = prod_res.json()["id"]
        assert client.post("/api/v1/cart/items", json={"product_id": pid, "quantity": 2}).status_code == 200

        chk_res = client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "mp-oauth-idem-1"},
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Cliente Teste MP",
                "customer_phone": "11977776666",
                "shipping_address": "Av. Brasil, 500 — São Paulo/SP",
                "payment_method": "mercadopago_sandbox",
            },
        )
        assert chk_res.status_code == 201
        order_data = chk_res.json()
        assert order_data["status"] == "pending"
        assert order_data["payment_status"] == "pending"
        assert order_data["payment_environment"] == "sandbox"
        assert order_data["checkout_url"].startswith("https://sandbox.mercadopago.com.br")
        order_num = order_data["order_number"]
        app.state.expected_ext_ref = order_num
        app.state.expected_total = float(order_data["total_amount"])

        # Webhook sem assinatura valida e bloqueado com 401
        bad_wh = client.post(
            "/api/v1/webhooks/mercadopago?data.id=99887766&type=payment",
            headers={"X-Signature": "ts=1742505638,v1=deadbeef", "X-Request-Id": "req-bad-1"},
            json={"action": "payment.updated", "data": {"id": "99887766"}, "type": "payment"},
        )
        assert bad_wh.status_code == 401

        # Webhook autenticado aprova pagamento e dispara Wuzapi uma unica vez
        ts_now = "1742505638"
        req_id = "mp-req-99887766"
        sig_ok = _mp_signature("99887766", req_id, ts_now, webhook_secret)
        ok_wh = client.post(
            "/api/v1/webhooks/mercadopago?data.id=99887766&type=payment",
            headers={"X-Signature": sig_ok, "X-Request-Id": req_id},
            json={"id": "evt-99887766", "action": "payment.updated", "data": {"id": "99887766"}, "type": "payment"},
        )
        assert ok_wh.status_code == 200
        assert ok_wh.json()["status"] == "processed"
        assert ok_wh.json()["payment_status"] == "paid"
        assert ok_wh.json()["order_status"] == "confirmed"
        # Um aviso para vendas e a confirmacao do cliente
        assert len(wuzapi_sent) == 2
        assert "Pedido: Pago online" in wuzapi_sent[0]["Body"]
        assert "Pagamento: Aprovado" in wuzapi_sent[1]["Body"]

        # Replay idempotente nao notifica duas vezes
        replay_wh = client.post(
            "/api/v1/webhooks/mercadopago?data.id=99887766&type=payment",
            headers={"X-Signature": sig_ok, "X-Request-Id": req_id},
            json={"id": "evt-99887766", "action": "payment.updated", "data": {"id": "99887766"}, "type": "payment"},
        )
        assert replay_wh.status_code == 200
        assert replay_wh.json()["status"] == "duplicate_ignored"
        assert len(wuzapi_sent) == 2

        order_check = client.get(f"/api/v1/orders/{order_num}")
        assert order_check.status_code == 200
        assert order_check.json()["status"] == "confirmed"
        assert order_check.json()["payment_status"] == "paid"


def test_mercadopago_local_sandbox_flow_and_atomic_stock_restore_on_reject(tmp_path: Path) -> None:
    app, settings = _make_mp_app(tmp_path, with_oauth=False)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        # Sem conexao Mercado Pago, /checkout continua com blur "Em desenvolvimento"
        assert login_customer_with_2fa(client).status_code == 200
        pre_checkout_html = client.get("/checkout").text
        assert "Em desenvolvimento" in pre_checkout_html
        assert 'id="mp-checkout-form"' not in pre_checkout_html

        # Admin ativa Sandbox local em 1 clique
        assert login_admin_with_2fa(client).status_code == 200
        unlock_mercadopago(client)
        conn_res = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-sandbox",
            json={"collector_email": "teste.sandbox@loja.com"},
        )
        assert conn_res.status_code == 200
        assert conn_res.json()["connection_mode"] == "local_sandbox"
        assert conn_res.json()["is_checkout_ready"] is True

        # Volta como comprador, checa estoque inicial e cria pedido Sandbox
        assert login_customer_with_2fa(client).status_code == 200
        prod = client.get("/api/v1/products/cafeteira-italiana-3-xicaras").json()
        pid = prod["id"]
        initial_stock = prod["inventory"]["sellable_quantity"]
        assert initial_stock >= 3

        assert client.post("/api/v1/cart/items", json={"product_id": pid, "quantity": 2}).status_code == 200
        chk_reject = client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "sbx-rej-1"},
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Comprador Teste",
                "customer_phone": "11999990000",
                "payment_method": "mercadopago_sandbox",
            },
        )
        assert chk_reject.status_code == 201
        rej_order = chk_reject.json()
        rej_num = rej_order["order_number"]
        assert rej_order["checkout_url"] == f"/pagamento-simulado/{rej_num}"

        # Estoque reservado/baixado temporariamente enquanto pendente
        after_order_stock = client.get("/api/v1/products/cafeteira-italiana-3-xicaras").json()["inventory"]["sellable_quantity"]
        assert after_order_stock == initial_stock - 2

        # Pagina do simulador Sandbox abre com QR SVG e acoes
        sbx_page = client.get(rej_order["checkout_url"])
        assert sbx_page.status_code == 200
        assert "Pagamento simulado" in sbx_page.text
        # A conta simulada nao se apresenta como Mercado Pago em nenhuma tela do cliente
        for path in (rej_order["checkout_url"], "/checkout", "/pedidos", f"/pagamento/resultado/{rej_num}"):
            page = client.get(path).text.split("<main", 1)[-1]
            assert "Mercado Pago" not in page and "sandbox" not in page.lower().replace("mercadopago_sandbox", ""), path
        assert "data:image/svg+xml" in sbx_page.text

        # Simula recusa -> pedido segue pendente (cliente pode tentar de novo) e estoque segue baixado
        sim_rej = client.post(
            f"/api/v1/orders/{rej_num}/mercadopago/simulate",
            json={"decision": "rejected", "payment_method": "credit_card"},
        )
        assert sim_rej.status_code == 200
        assert sim_rej.json()["order_status"] == "pending"
        assert sim_rej.json()["payment_status"] == "pending"
        retry_page = client.get(f"/pedidos?mp_order={rej_num}&mp_result=failure")
        assert f'href="{rej_order["checkout_url"]}"' in retry_page.text

        # Sem nova tentativa no prazo -> pedido expira e estoque volta atomicamente
        with app.state.db_manager.session_factory() as db:
            unpaid = db.scalar(select(Order).where(Order.order_number == rej_num))
            unpaid.created_at = utc_now() - timedelta(hours=2)
            db.commit()
            assert expire_unpaid_online_orders(db, settings) == [rej_num]

        restored_stock = client.get("/api/v1/products/cafeteira-italiana-3-xicaras").json()["inventory"]["sellable_quantity"]
        assert restored_stock == initial_stock

        # Segundo pedido aprovado via PIX Sandbox
        assert client.post("/api/v1/cart/items", json={"product_id": pid, "quantity": 1}).status_code == 200
        chk_ok = client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "sbx-ok-2"},
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Comprador Teste",
                "customer_phone": "11999990000",
                "shipping_address": "Rua Vergueiro, 1000 — São Paulo/SP",
                "payment_method": "mercadopago_sandbox",
            },
        )
        assert chk_ok.status_code == 201
        ok_num = chk_ok.json()["order_number"]

        sim_ok = client.post(
            f"/api/v1/orders/{ok_num}/mercadopago/simulate",
            json={"decision": "approved", "payment_method": "pix"},
        )
        assert sim_ok.status_code == 200
        assert sim_ok.json()["order_status"] == "confirmed"
        assert sim_ok.json()["payment_status"] == "paid"

        # Toque duplo em pagar: o historico guarda uma aprovacao so
        again = client.post(
            f"/api/v1/orders/{ok_num}/mercadopago/simulate",
            json={"decision": "approved", "payment_method": "pix"},
        )
        assert again.status_code == 200 and again.json()["payment_status"] == "paid"
        with app.state.db_manager.session_factory() as db:
            approved = select(AuditLog).where(AuditLog.action == "mercadopago.payment_approved")
            assert len(db.scalars(approved).all()) == 1

        orders_page = client.get(f"/pedidos?mp_order={ok_num}&mp_result=success")
        assert orders_page.status_code == 200
        assert ok_num in orders_page.text
        assert "processado. Confira" in orders_page.text

        # Admin enxerga transacoes no painel de integracoes
        assert login_admin_with_2fa(client).status_code == 200
        txs = client.get("/api/v1/admin/integrations/mercadopago/transactions").json()["items"]
        assert len(txs) == 2


def test_mercadopago_production_blocks_local_sandbox_and_requires_webhook_secret(tmp_path: Path) -> None:
    app, settings = _make_mp_app(tmp_path, app_env="production", with_oauth=False, webhook_secret=None)
    with TestClient(app, base_url="https://testserver") as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        assert login_admin_with_2fa(client).status_code == 200
        unlock_mercadopago(client)
        prod_local = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-sandbox",
            json={},
        )
        assert prod_local.status_code == 422

        wh_no_secret = client.post(
            "/api/v1/webhooks/mercadopago?data.id=123&type=payment",
            json={"data": {"id": "123"}, "type": "payment"},
        )
        assert wh_no_secret.status_code == 401


def test_frontend_fetch_wrappers_preserve_content_type_with_custom_headers(seeded_client: TestClient) -> None:
    """Garante que apiJson/adminApi nunca apagam Content-Type quando headers customizados (Idempotency-Key) sao passados."""
    for asset_path in (
        "/static/js/store.js",
        "/static/js/admin.js",
    ):
        txt = seeded_client.get(asset_path).text
        assert "...restOptions" in txt or "...restOpts" in txt
        headers_idx = txt.find("headers: { ...baseHeaders")
        spread_idx = txt.find("...rest")
        assert headers_idx != -1 and spread_idx != -1
        assert spread_idx < headers_idx
