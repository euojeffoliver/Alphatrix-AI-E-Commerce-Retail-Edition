"""Ataques conhecidos e a defesa da loja contra cada um."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.models import Conversation, Message, Order, Reservation, User
from app.exceptions import DomainValidationError
from app.main import create_app
from app.services import mercadopago_service
from app.services.security import create_session_token
from app.services.totp_service import compute_totp
from app.services.wuzapi_service import validate_wuzapi_url
from tests.seed_fixtures import (
    FakeRedisLockoutClient,
    login_admin_with_2fa,
    unlock_mercadopago,
    register_customer_with_2fa,
    seed_database,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_app(
    tmp_path: Path,
    *,
    app_env: str = "testing",
    app_domain: str | None = None,
) -> FastAPI:
    data_dir = tmp_path / f"sec_{secrets.token_hex(4)}"
    extra: dict[str, Any] = {}
    if app_env == "production":
        extra["secret_key"] = "prod-strong-random-secret-key-for-testing-only-64chars-" + secrets.token_hex(8)
        extra["debug"] = False
        extra["database_url"] = f"sqlite:///{(data_dir / 'prod_sim.db').resolve()}"
    else:
        extra["database_url"] = f"sqlite:///{data_dir / 'app.db'}"
        extra["debug"] = True

    settings = Settings(
        _env_file=None,
        app_env=app_env,
        app_domain=app_domain,
        redis_url=None,
        google_api_key=None,
        rate_limit_requests_per_minute=500,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
        **extra,
    )
    app = create_app(settings=settings)
    if app_env == "production":
        app.state.redis_client = FakeRedisLockoutClient()
    app.state.chat_service = ChatService(
        settings=app.state.settings,
        rag_service=app.state.rag_service,
        use_configured_llm=False,
    )
    return app


def test_block_simulated_payments_in_production(tmp_path: Path) -> None:
    app = _make_app(tmp_path, app_env="production", app_domain="loja.alphatrix.test")
    with TestClient(app, base_url="https://loja.alphatrix.test") as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        reg, ver = register_customer_with_2fa(
            client,
            {
                "full_name": "Cliente Prod",
                "email": "prod.buyer@alphatrix.test",
                "password": f"Prod!x{secrets.token_hex(5)}9",
                "phone": "11912345678",
            },
        )
        assert reg.status_code == 201 and ver.status_code == 200
        prod = client.get("/api/v1/products/AX-001").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200

        for bad_method in ("simulated_pix", "simulated_credit_card", "mercadopago_sandbox"):
            resp = client.post(
                "/api/v1/checkout",
                json={
                    "fulfillment_mode": "delivery",
                    "customer_name": "Cliente Prod",
                    "customer_phone": "11912345678",
                    "shipping_address": "Rua Producao, 100 - Centro",
                    "payment_method": bad_method,
                },
            )
            assert resp.status_code == 422, f"{bad_method} deveria ser bloqueado em producao"

        # Retirada na loja continua permitida em producao
        ok = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Cliente Prod",
                "customer_phone": "11912345678",
                "payment_method": "pickup_pix",
            },
        )
        assert ok.status_code == 201


def test_cross_channel_whatsapp_session_isolation(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)
            conv = Conversation(
                session_id="wuzapi_5511988887777",
                channel="whatsapp_wuzapi",
                user_id=None,
                status="active",
            )
            db.add(conv)
            db.flush()
            db.add(
                Message(
                    conversation_id=conv.id,
                    sender="user",
                    modality="text",
                    content="Meu CPF e endereco secreto no WhatsApp",
                )
            )
            db.commit()

        # Visitante anonimo NAO consegue ler nem postar na sessao do WhatsApp
        assert client.get("/api/v1/chat/sessions/wuzapi_5511988887777").status_code == 403
        assert (
            client.post(
                "/api/v1/chat/message",
                json={"session_id": "wuzapi_5511988887777", "message": "Oi"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/chat/message",
                json={"session_id": "meta_5511988887777", "message": "Oi"},
            ).status_code
            == 403
        )

        # Cliente autenticado comum tambem e bloqueado (nao pode apropriar sessao)
        reg, ver = register_customer_with_2fa(
            client,
            {
                "full_name": "Atacante Web",
                "email": "attacker@alphatrix.local",
                "password": f"Atk!{secrets.token_hex(5)}9",
            },
        )
        assert reg.status_code == 201 and ver.status_code == 200
        assert client.get("/api/v1/chat/sessions/wuzapi_5511988887777").status_code == 403

        # Admin autenticado com 2FA pode inspecionar o historico externo
        assert login_admin_with_2fa(client).status_code == 200
        adm_hist = client.get("/api/v1/chat/sessions/wuzapi_5511988887777")
        assert adm_hist.status_code == 200


def test_mercadopago_amount_currency_and_no_late_regression(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        unlock_mercadopago(client)
        assert (
            client.post(
                "/api/v1/admin/integrations/mercadopago/connect-sandbox",
                json={"environment": "sandbox"},
            ).status_code
            == 200
        )

        reg, ver = register_customer_with_2fa(
            client,
            {
                "full_name": "Pagador MP",
                "email": "payer@alphatrix.local",
                "password": f"Pay!{secrets.token_hex(5)}9",
                "phone": "11955556666",
            },
        )
        assert reg.status_code == 201 and ver.status_code == 200
        prod = client.get("/api/v1/products/AX-001").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200
        chk = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Pagador MP",
                "customer_phone": "11955556666",
                "payment_method": "mercadopago_sandbox",
            },
        )
        assert chk.status_code == 201
        order_num = chk.json()["order_number"]

        # Forca modo oauth_sandbox na conexao e simula API Mercado Pago retornando valor abaixo do pedido
        with app.state.db_manager.session_factory() as db:
            conn = mercadopago_service.get_active_mp_connection(db)
            assert conn is not None
            conn.connection_mode = "oauth_sandbox"
            db.commit()
            seller_id = conn.mp_user_id

            def underpaid_handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "id": 999111,
                        "status": "approved",
                        "status_detail": "accredited",
                        "payment_method_id": "pix",
                        "external_reference": order_num,
                        "collector_id": seller_id,
                        "transaction_amount": 1.00,
                        "currency_id": "BRL",
                    },
                )

            with pytest.raises(DomainValidationError, match="inferior ao total"):
                mercadopago_service.reconcile_mercadopago_payment(
                    db,
                    app.state.settings,
                    data_id="999111",
                    mp_transport=httpx.MockTransport(underpaid_handler),
                )

            # Aprovacao com valor exato passa, e evento 'rejected' posterior NAO reverte pedido aprovado
            order_row = db.scalar(select(Order).where(Order.order_number == order_num))
            assert order_row is not None
            exact_amount = float(order_row.total_amount)

            def valid_handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "id": 999222,
                        "status": "approved",
                        "status_detail": "accredited",
                        "payment_method_id": "pix",
                        "external_reference": order_num,
                        "collector_id": seller_id,
                        "transaction_amount": exact_amount,
                        "currency_id": "BRL",
                    },
                )

            ok_res = mercadopago_service.reconcile_mercadopago_payment(
                db,
                app.state.settings,
                data_id="999222",
                mp_transport=httpx.MockTransport(valid_handler),
            )
            assert ok_res["payment_status"] == "paid"

            def late_rejected_handler(req: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "id": 999222,
                        "status": "rejected",
                        "external_reference": order_num,
                        "collector_id": seller_id,
                        "transaction_amount": exact_amount,
                        "currency_id": "BRL",
                    },
                )

            late_res = mercadopago_service.reconcile_mercadopago_payment(
                db,
                app.state.settings,
                data_id="999222",
                mp_transport=httpx.MockTransport(late_rejected_handler),
            )
            assert late_res["status"] == "ignored_already_approved"
            assert late_res["payment_status"] == "paid"


def test_reservation_lookup_masks_pii_for_other_logged_in_users(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        # Cliente A cria reserva avulsa
        resv = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AX-001 para receber em casa, meu nome é Maria Privada, telefone 11988881111, pagamento PIX"
            },
        )
        assert resv.status_code == 200
        with app.state.db_manager.session_factory() as db:
            r_row = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert r_row is not None
            code = r_row.reservation_code

        # Cliente B (outro usuario autenticado!) consulta a reserva de A -> PII DEVE vir mascarada
        reg, ver = register_customer_with_2fa(
            client,
            {
                "full_name": "Outro Usuario B",
                "email": "userb@alphatrix.local",
                "password": f"UsrB!{secrets.token_hex(5)}9",
                "phone": "11977772222",
            },
        )
        assert reg.status_code == 201 and ver.status_code == 200
        leak_check = client.get(f"/api/v1/reservations/{code}").json()
        assert leak_check["customer_name"] != "Maria Privada"
        assert leak_check["customer_phone"] != "11988881111"

        # Admin ve dados completos sem mascara
        assert login_admin_with_2fa(client).status_code == 200
        adm_check = client.get(f"/api/v1/reservations/{code}").json()
        assert adm_check["customer_name"] == "Maria Privada"


def test_css_injection_blocked_in_theme_tokens_and_stepup_revoked(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200
        # Desbloqueia 2FA Website step-up
        with app.state.db_manager.session_factory() as db:
            from app.services.security import decrypt_secret

            admin = db.scalar(select(User).where(User.role == "admin"))
            assert admin is not None
            totp_secret = decrypt_secret(admin.totp_secret_enc, app.state.settings)
        unlock = client.post(
            "/api/v1/admin/website/branding/unlock-2fa",
            json={"code": compute_totp(totp_secret)},
        )
        assert unlock.status_code == 200
        captured_stepup = unlock.json()["stepup_token"]

        # Injecao CSS em theme_tokens e bloqueada
        css_inj = client.put(
            "/api/v1/admin/store/settings",
            json={
                "theme_tokens": {
                    "primary_color": "#000; } body { background: url(https://evil.test/leak); }",
                }
            },
        )
        assert css_inj.status_code == 422

        # Trancar modulo Website revoga o step-up token no servidor (nem via header passa mais)
        lock = client.post("/api/v1/admin/website/branding/lock-2fa")
        assert lock.status_code == 200
        replay = client.get(
            "/api/v1/admin/website/branding",
            headers={"X-Website-2FA-Token": captured_stepup},
        )
        assert replay.status_code == 403


def test_ssrf_url_validation_blocks_obfuscated_and_ipv6_metadata() -> None:
    for blocked in (
        "http://169.254.169.254/latest/meta-data/",
        "http://[::ffff:169.254.169.254]/",
        "http://[fd00:ec2::254]/",
        "http://[fe80::1]:8080",
        "http://2852039166/",
        "http://0xa9fea9fe/",
        "http://100.100.100.200/",
        "http://0.0.0.0:8080",
        "http://metadata.goog/",
        "http://user:pass@127.0.0.1:8080",
        "file:///etc/passwd",
    ):
        with pytest.raises(DomainValidationError):
            validate_wuzapi_url(blocked)

    assert validate_wuzapi_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"
    assert validate_wuzapi_url("https://wuzapi.loja.com/") == "https://wuzapi.loja.com"


def test_cart_bola_isolation_between_users(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client_a, TestClient(app) as client_b:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        reg_a, ver_a = register_customer_with_2fa(
            client_a,
            {
                "full_name": "Usuario A",
                "email": "carta@alphatrix.local",
                "password": f"CartA!{secrets.token_hex(5)}9",
            },
        )
        assert reg_a.status_code == 201 and ver_a.status_code == 200
        prod = client_a.get("/api/v1/products/AX-001").json()
        add_a = client_a.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 2})
        assert add_a.status_code == 200
        token_a = add_a.headers["X-Cart-Token"]

        # Visitante B usando o X-Cart-Token do Usuario A NAO pode ver nem apropriar o carrinho de A
        steal_anon = client_b.get("/api/v1/cart", headers={"X-Cart-Token": token_a})
        assert steal_anon.status_code == 200
        assert steal_anon.json()["items"] == []
        assert steal_anon.headers["X-Cart-Token"] != token_a

        # Usuario A continua com seus 2 itens intactos
        still_a = client_a.get("/api/v1/cart")
        assert len(still_a.json()["items"]) == 1
        assert still_a.json()["items"][0]["quantity"] == 2


def test_headers_csrf_redirects_authver_and_prod_health(tmp_path: Path) -> None:
    app = _make_app(tmp_path, app_env="production", app_domain="loja.alphatrix.test")
    with TestClient(app, base_url="https://loja.alphatrix.test") as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        # Host spoofado bloqueado mesmo em GET em producao
        spoof_get = client.get("/health", headers={"Host": "evil.attacker.test"})
        assert spoof_get.status_code == 403

        # /health em producao nao expoe detalhes internos (modelos, dialeto)
        health = client.get("/health")
        assert health.status_code == 200
        hjson = health.json()
        assert hjson["components"]["database"]["details"] == {}
        assert hjson["components"]["ai_configuration"]["details"] == {}

        # Sec-Fetch-Site: cross-site e Referer externo rejeitados em POST sem Origin
        csrf_sfs = client.post(
            "/api/v1/cart/items",
            json={"product_id": 1, "quantity": 1},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert csrf_sfs.status_code == 403
        csrf_ref = client.post(
            "/api/v1/cart/items",
            json={"product_id": 1, "quantity": 1},
            headers={"Referer": "https://evil.attacker.test/phish"},
        )
        assert csrf_ref.status_code == 403

        # Open Redirect /\evil.com neutralizado em /login
        login_page = client.get("/login?next=/\\evil.com")
        assert login_page.status_code == 200
        assert "evil.com" not in login_page.text

        # Token de sessao sem claim auth_ver e rejeitado por /api/v1/auth/me
        legacy_no_ver = create_session_token(
            user_id=1, role="admin", settings=app.state.settings, mfa_verified=True, auth_version=None
        )
        assert (
            client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {legacy_no_ver}"}).status_code
            == 401
        )


def test_static_infra_and_ci_hardening() -> None:
    compose = (REPO_ROOT / "deploy" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "REDISCLI_AUTH" in compose
    assert 'redis-cli", "-a"' not in compose
    assert ":latest" not in compose

    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "contents: read" in ci
    assert "bandit" in ci and "pip-audit" in ci
