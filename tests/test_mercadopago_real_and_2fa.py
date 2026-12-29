"""Testes do Mercado Pago em Producao Real (Access Token + Public Key) e barreira Step-Up 2FA com blur no /admin."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import hmac
import json
from pathlib import Path
import secrets
from typing import Any

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
from sqlalchemy import select

from app.config import Settings
from app.database.models import MercadoPagoConnection, Order, User
from app.main import create_app
from app.services.security import decrypt_secret
from app.services.totp_service import compute_totp
from tests.seed_fixtures import (
    FakeRedisLockoutClient,
    login_admin_with_2fa,
    login_customer_with_2fa,
    seed_database,
)


def _mp_signature(data_id: str, req_id: str, ts: str, secret: str) -> str:
    manifest = f"id:{data_id.lower()};request-id:{req_id};ts:{ts};"
    digest = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"ts={ts},v1={digest}"


def _make_real_mp_app(tmp_path: Path, *, app_env: str = "production"):
    data_dir = tmp_path / f"mp_real_{secrets.token_hex(4)}"
    db_path = (data_dir / "mp_real.db").resolve()
    settings = Settings(
        _env_file=None,
        app_env=app_env,
        debug=False if app_env == "production" else True,
        app_domain="loja.alphatrix.com.br" if app_env == "production" else None,
        secret_key=f"mp-real-prod-secret-key-{secrets.token_hex(24)}",
        database_url=f"sqlite:///{db_path}",
        redis_url=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
        google_api_key=SecretStr("test-google-key-placeholder"),
        rate_limit_requests_per_minute=500,
    )
    app = create_app(settings)
    app.state.redis_client = FakeRedisLockoutClient()
    return app, settings


def _get_admin_totp_code(app) -> str:
    with app.state.db_manager.session_factory() as db:
        admin = db.scalar(select(User).where(User.role == "admin"))
        assert admin is not None and admin.totp_secret_enc
        secret = decrypt_secret(admin.totp_secret_enc, app.state.settings)
        # Permite usar o mesmo codigo de novo sem esperar o relogio virar
        admin.totp_last_step = None
        db.commit()
        return compute_totp(secret)


def test_admin_mercadopago_card_renders_blur_2fa_gate_and_enforces_stepup_backend(
    tmp_path: Path,
) -> None:
    """Card do Mercado Pago no /admin renderiza blur + botao 2FA e bloqueia mutacoes sem Step-Up 2FA."""
    app, settings = _make_real_mp_app(tmp_path, app_env="testing")

    def mp_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/users/me"):
            return httpx.Response(
                200,
                json={"id": 55443322, "email": "financeiro@loja.com.br", "nickname": "LOJA_REAL_MP"},
            )
        return httpx.Response(404, json={"error": "not_found"})

    app.state.mercadopago_http_transport = httpx.MockTransport(mp_handler)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        assert login_admin_with_2fa(client).status_code == 200

        # HTML do /admin contem palco com blur, inert, botao 2FA e campos Access Token + Public Key
        admin_html = client.get("/admin").text
        assert 'id="mp-2fa-stage"' in admin_html
        assert 'id="mp-2fa-blur-content" class="ax-dev-blur-content" inert' in admin_html
        assert 'id="mp-2fa-overlay"' in admin_html
        assert 'id="mp-2fa-open-btn"' in admin_html
        # A conta simulada usa a mesma protecao, com o conteudo travado antes do codigo
        assert 'id="mp-sim-2fa-stage" data-lock="stage" class="ax-mp-2fa-stage is-locked"' in admin_html
        assert 'id="mp-sim-2fa-overlay"' in admin_html
        assert 'id="mp-public-key-input"' in admin_html
        assert 'id="mp-token-env-select"' in admin_html

        # Mesmo logado como admin, configurar token/settings/disconnect sem Step-Up 2FA retorna 403
        blocked_tok = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-token",
            json={
                "code": _get_admin_totp_code(app),
                "access_token": "APP_USR-1234567890-REAL-TOKEN",
                "public_key": "APP_USR-9876543210-REAL-PK",
                "sandbox_enabled": False,
            },
        )
        assert blocked_tok.status_code == 403
        assert blocked_tok.json()["error"]["details"]["code"] == "MERCADOPAGO_2FA_REQUIRED"

        blocked_set = client.put(
            "/api/v1/admin/integrations/mercadopago/settings",
            json={"checkout_enabled": True},
        )
        assert blocked_set.status_code == 403
        assert blocked_set.json()["error"]["details"]["code"] == "MERCADOPAGO_2FA_REQUIRED"

        blocked_disc = client.post("/api/v1/admin/integrations/mercadopago/disconnect")
        assert blocked_disc.status_code == 403

        # Codigo 2FA incorreto falha com 401; codigo valido desbloqueia
        bad_unlock = client.post(
            "/api/v1/admin/integrations/mercadopago/2fa/unlock",
            json={"code": "000000"},
        )
        assert bad_unlock.status_code == 401

        unlock_res = client.post(
            "/api/v1/admin/integrations/mercadopago/2fa/unlock",
            json={"code": _get_admin_totp_code(app)},
        )
        assert unlock_res.status_code == 200
        assert "stepup_token" not in unlock_res.json()
        stepup_token = client.cookies["alphatrix_mp_2fa"]

        # Mesmo com a tela desbloqueada, gravar credencial pede um codigo novo
        no_code = {"access_token": "APP_USR-1234567890-REAL-TOKEN", "sandbox_enabled": False}
        url = "/api/v1/admin/integrations/mercadopago"
        assert client.post(f"{url}/connect-token", json=no_code).status_code == 422
        wrong_code = client.post(f"{url}/connect-token", json={**no_code, "code": "000000"})
        assert wrong_code.status_code == 401
        new_secret = {"webhook_secret": "assinatura-de-outra-pessoa"}
        assert client.put(f"{url}/settings", json=new_secret).status_code == 422

        # Rejeita token TEST-... quando o admin seleciona Producao Real (sandbox_enabled=False)
        test_in_prod = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-token",
            json={
                "code": _get_admin_totp_code(app),
                "access_token": "TEST-1234567890-SANDBOX",
                "public_key": "APP_USR-9876543210-REAL-PK",
                "sandbox_enabled": False,
            },
        )
        assert test_in_prod.status_code == 422

        test_pk_in_prod = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-token",
            json={
                "code": _get_admin_totp_code(app),
                "access_token": "APP_USR-1234567890-REAL-TOKEN",
                "public_key": "TEST-9876543210-SBX-PK",
                "sandbox_enabled": False,
            },
        )
        assert test_pk_in_prod.status_code == 422

        # Conecta credenciais reais de Producao (APP_USR-...) com Public Key + Webhook Secret
        ok_conn = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-token",
            json={
                "code": _get_admin_totp_code(app),
                "access_token": "APP_USR-887766554433-PROD-SECRET",
                "public_key": "APP_USR-11223344-5566-7788-PROD-PK",
                "webhook_secret": "mp-prod-wh-secret-999",
                "sandbox_enabled": False,
            },
        )
        assert ok_conn.status_code == 200
        body = ok_conn.json()
        assert body["connection_mode"] == "production_token"
        assert body["sandbox_enabled"] is False
        assert body["has_public_key"] is True
        assert body["public_key"] == "APP_USR-11223344-5566-7788-PROD-PK"
        assert body["has_webhook_secret"] is True

        # Ao clicar em Bloquear 2FA, o jti e revogado no servidor e a Public Key volta a ficar oculta
        lock_res = client.post("/api/v1/admin/integrations/mercadopago/2fa/lock")
        assert lock_res.status_code == 200
        assert lock_res.json()["unlocked"] is False

        st_locked = client.get("/api/v1/admin/integrations/status").json()["mercadopago"]
        assert st_locked["stepup_2fa_unlocked"] is False
        assert st_locked["public_key"] is None
        assert st_locked["public_key_masked"] is not None

        replay_after_lock = client.put(
            "/api/v1/admin/integrations/mercadopago/settings",
            headers={"X-MercadoPago-2FA-Token": stepup_token},
            json={"checkout_enabled": False},
        )
        assert replay_after_lock.status_code == 403


def test_real_production_mercadopago_checkout_and_webhook_without_simulation(
    tmp_path: Path,
) -> None:
    """Fluxo fim a fim em APP_ENV=production com Access Token + Public Key reais, init_point oficial e webhook HMAC."""
    app, settings = _make_real_mp_app(tmp_path, app_env="production")
    webhook_secret = "whsec-real-production-2026"
    captured_pref_payload: dict[str, Any] = {}

    def mp_prod_handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.endswith("/users/me"):
            assert request.headers.get("Authorization") == "Bearer APP_USR-REAL-PROD-TOKEN-2026"
            return httpx.Response(
                200,
                json={"id": 10203040, "email": "recebedor@alphatrix.com.br", "nickname": "ALPHATRIX_OFICIAL"},
            )
        if url_str.endswith("/checkout/preferences"):
            body = json.loads(request.content.decode("utf-8"))
            captured_pref_payload.update(body)
            return httpx.Response(
                201,
                json={
                    "id": "pref_prod_real_9001",
                    "init_point": "https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=pref_prod_real_9001",
                    "sandbox_init_point": "https://sandbox.mercadopago.com.br/checkout/v1/redirect?pref_id=pref_prod_real_9001",
                },
            )
        if "/v1/payments/777888999" in url_str:
            return httpx.Response(
                200,
                json={
                    "id": 777888999,
                    "collector_id": 10203040,
                    "live_mode": True,
                    "status": "approved",
                    "status_detail": "accredited",
                    "payment_method_id": "pix",
                    "external_reference": getattr(app.state, "expected_order_num", ""),
                    "transaction_amount": float(getattr(app.state, "expected_total", Decimal("0.00"))),
                    "currency_id": "BRL",
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    app.state.mercadopago_http_transport = httpx.MockTransport(mp_prod_handler)

    with TestClient(app, base_url="https://loja.alphatrix.com.br") as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        # Admin loga, desbloqueia Step-Up 2FA e ativa Mercado Pago Real
        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.post(
                "/api/v1/admin/integrations/mercadopago/2fa/unlock",
                json={"code": _get_admin_totp_code(app)},
            ).status_code
            == 200
        )
        conn_res = client.post(
            "/api/v1/admin/integrations/mercadopago/connect-token",
            json={
                "code": _get_admin_totp_code(app),
                "access_token": "APP_USR-REAL-PROD-TOKEN-2026",
                "public_key": "APP_USR-REAL-PROD-PUBLIC-KEY-2026",
                "webhook_secret": webhook_secret,
                "sandbox_enabled": False,
            },
        )
        assert conn_res.status_code == 200, conn_res.text
        assert conn_res.json()["connection_mode"] == "production_token"
        assert conn_res.json()["sandbox_enabled"] is False

        with app.state.db_manager.session_factory() as db:
            row = db.scalar(select(MercadoPagoConnection).where(MercadoPagoConnection.is_active.is_(True)))
            assert row is not None
            assert "APP_USR-REAL-PROD-TOKEN-2026" not in row.access_token_enc
            assert row.webhook_secret_enc is not None
            assert webhook_secret not in row.webhook_secret_enc

        # Comprador loga, ve badge de PRODUCAO (sem Sandbox) e finaliza com mercadopago_checkout
        assert login_customer_with_2fa(client).status_code == 200
        checkout_html = client.get("/checkout").text
        assert "PAGAMENTO SEGURO · PRODUÇÃO" in checkout_html
        assert "MODO SANDBOX — TESTE" not in checkout_html
        assert 'data-mp-payment-method="mercadopago_checkout"' in checkout_html

        prod = client.get("/api/v1/products/cafeteira-italiana-3-xicaras").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200

        chk_res = client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": "prod-real-mp-001"},
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Cliente Real Produção",
                "customer_phone": "11988887777",
                "shipping_address": "Av. Paulista, 1578 — São Paulo/SP",
                "payment_method": "mercadopago_checkout",
            },
        )
        assert chk_res.status_code == 201, chk_res.text
        order_payload = chk_res.json()
        order_num = order_payload["order_number"]
        assert order_payload["payment_environment"] == "production"
        assert order_payload["checkout_url"] == (
            "https://www.mercadopago.com.br/checkout/v1/redirect?pref_id=pref_prod_real_9001"
        )
        assert captured_pref_payload["notification_url"] == (
            "https://loja.alphatrix.com.br/api/v1/webhooks/mercadopago"
        )
        assert captured_pref_payload["auto_return"] == "approved"

        # Tentativa de simular pagamento em producao e bloqueada
        sim_attempt = client.post(
            f"/api/v1/orders/{order_num}/mercadopago/simulate",
            json={"decision": "approved", "payment_method": "pix"},
        )
        assert sim_attempt.status_code == 403

        # Webhook oficial com assinatura HMAC aprova o pedido real
        app.state.expected_order_num = order_num
        app.state.expected_total = Decimal(str(order_payload["total_amount"]))
        ts_val = "1766430000"
        req_id = "mp-prod-req-777888999"
        sig = _mp_signature("777888999", req_id, ts_val, webhook_secret)

        wh_res = client.post(
            "/api/v1/webhooks/mercadopago?data.id=777888999&type=payment",
            headers={"X-Signature": sig, "X-Request-Id": req_id},
            json={"id": "evt-prod-777888999", "action": "payment.updated", "data": {"id": "777888999"}, "type": "payment"},
        )
        assert wh_res.status_code == 200, wh_res.text
        assert wh_res.json()["payment_status"] == "paid"
        assert wh_res.json()["order_status"] == "confirmed"
        assert wh_res.json()["environment"] == "production"

        with app.state.db_manager.session_factory() as db:
            db_order = db.scalar(select(Order).where(Order.order_number == order_num))
            assert db_order is not None
            assert db_order.status == "confirmed"
            assert db_order.payment_status == "paid"
