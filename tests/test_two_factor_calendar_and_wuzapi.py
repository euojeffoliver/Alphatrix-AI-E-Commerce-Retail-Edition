"""2FA obrigatorio, Google Agenda e WhatsApp pelo Wuzapi."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.models import (
    User,
    Delivery,
    GoogleCalendarConnection,
    NotificationDispatchLog,
    WebhookProcessedEvent,
    WuzapiConfig,
)
from app.main import create_app
from app.services.totp_service import compute_totp
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_TOTP_SECRET,
    TEST_CUSTOMER_EMAIL,
    TEST_CUSTOMER_PASSWORD,
    TEST_CUSTOMER_TOTP_SECRET,
    get_customer_totp_code,
    login_admin_with_2fa,
    login_customer_with_2fa,
    seed_database,
    seed_verified_order,
)


def _make_integration_app(tmp_path: Path) -> FastAPI:
    data_dir = tmp_path / "int_data"
    settings = Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        database_url=f"sqlite:///{data_dir / 'integrations.db'}",
        redis_url=None,
        google_api_key=None,
        google_oauth_client_id="google-client-test-id",
        google_oauth_client_secret="google-client-test-secret",
        google_oauth_redirect_uri="http://testserver/api/v1/admin/integrations/google/callback",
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


class TestMandatoryTwoFactorAuthentication:
    """Garante 2FA TOTP obrigatorio em todos os logins, anti-replay e codigos de recuperacao."""

    def test_login_blocks_session_until_2fa_and_prevents_replay_and_bruteforce(
        self, seeded_client: TestClient
    ) -> None:
        # Login inicial com senha retorna apenas challenge 2FA (sem cookie nem access_token)
        login_res = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_CUSTOMER_EMAIL, "password": TEST_CUSTOMER_PASSWORD},
        )
        assert login_res.status_code == 200
        body = login_res.json()
        assert body["requires_2fa"] is True
        assert body["enrollment_required"] is False
        assert body["access_token"] is None
        assert body["challenge_token"]

        # Token de desafio NAO pode autenticar endpoints protegidos
        assert seeded_client.get("/api/v1/auth/me").status_code == 401
        assert (
            seeded_client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {body['challenge_token']}"},
            ).status_code
            == 401
        )

        # Codigo TOTP valido conclui login e libera sessao
        step0 = int(time.time())
        valid_code = compute_totp(TEST_CUSTOMER_TOTP_SECRET, for_time=step0)
        verify_res = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": body["challenge_token"], "code": valid_code},
        )
        assert verify_res.status_code == 200
        v_data = verify_res.json()
        assert v_data["requires_2fa"] is False
        assert v_data["access_token"]
        assert seeded_client.get("/api/v1/auth/me").status_code == 200
        st = seeded_client.get("/api/v1/auth/2fa/status").json()
        assert st["totp_verified"] is True
        assert st["remaining_recovery_codes"] == 8

        # Mesmo codigo TOTP na mesma janela de 30s NAO pode ser reutilizado (anti-replay)
        seeded_client.post("/api/v1/auth/logout")
        login_res2 = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_CUSTOMER_EMAIL, "password": TEST_CUSTOMER_PASSWORD},
        )
        challenge2 = login_res2.json()["challenge_token"]
        replay = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge2, "code": valid_code},
        )
        assert replay.status_code == 401

        # 4. 5 tentativas erradas bloqueiam/revogam o challenge token
        for _ in range(5):
            bad = seeded_client.post(
                "/api/v1/auth/2fa/verify",
                json={"challenge_token": challenge2, "code": "000000"},
            )
            assert bad.status_code == 401

        next_valid = compute_totp(TEST_CUSTOMER_TOTP_SECRET, for_time=step0 + 30)
        after_lock = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": challenge2, "code": next_valid},
        )
        assert after_lock.status_code == 401

    def test_2fa_error_is_coherent_with_validation_and_progressive_cooldown_30s_1m_5m(
        self, seeded_client: TestClient
    ) -> None:
        from app.services.totp_service import (
            check_attempt_cooldown,
            clear_failed_attempts,
            record_failed_attempt,
        )

        login_res = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_CUSTOMER_EMAIL, "password": TEST_CUSTOMER_PASSWORD},
        )
        ch = login_res.json()["challenge_token"]

        # 1o e 2o erro: informam formato real aceito (com ou sem hifen), sem exigir hifen falso
        err1 = seeded_client.post("/api/v1/auth/2fa/verify", json={"challenge_token": ch, "code": "000000"})
        assert err1.status_code == 401
        msg1 = err1.json()["error"]["message"]
        assert "com ou sem hífen" in msg1
        assert "Adicione o hífen" not in msg1

        err2 = seeded_client.post("/api/v1/auth/2fa/verify", json={"challenge_token": ch, "code": "000000"})
        assert err2.status_code == 401
        assert "com ou sem hífen" in err2.json()["error"]["message"]

        # 3o erro: bloqueia por 30 segundos sem contradizer a validacao de hifen
        err3 = seeded_client.post("/api/v1/auth/2fa/verify", json={"challenge_token": ch, "code": "000000"})
        assert err3.status_code == 401
        msg3 = err3.json()["error"]["message"]
        assert "30 segundos" in msg3
        assert "adicione o -" not in msg3.lower()

        # Valida escalonamento deterministico 3x=30s -> 5x=60s -> 10x=300s
        scope = "test_progressive_scope"
        t0 = 1_800_000_000.0
        assert record_failed_attempt(scope, now=t0) == (1, 0)
        assert record_failed_attempt(scope, now=t0 + 1) == (2, 0)
        assert record_failed_attempt(scope, now=t0 + 2) == (3, 30)
        assert check_attempt_cooldown(scope, now=t0 + 12) == 20
        assert check_attempt_cooldown(scope, now=t0 + 33) == 0

        # Apos esperar os 30s: 4o erro livre, 5o erro espera 1 minuto (60s)
        assert record_failed_attempt(scope, now=t0 + 33) == (4, 0)
        assert record_failed_attempt(scope, now=t0 + 34) == (5, 60)
        assert check_attempt_cooldown(scope, now=t0 + 64) == 30
        assert check_attempt_cooldown(scope, now=t0 + 95) == 0

        # Apos esperar 1 minuto: erros 6..9 livres, 10o erro espera 5 minutos (300s)
        for expected_n, offset in ((6, 95), (7, 96), (8, 97), (9, 98)):
            assert record_failed_attempt(scope, now=t0 + offset) == (expected_n, 0)
        assert record_failed_attempt(scope, now=t0 + 99) == (10, 300)
        assert check_attempt_cooldown(scope, now=t0 + 200) == 199
        assert check_attempt_cooldown(scope, now=t0 + 400) == 0
        clear_failed_attempts(scope)
        assert check_attempt_cooldown(scope, now=t0 + 400) == 0

    def test_registration_qr_enrollment_recovery_code_single_use_and_rotation(
        self, seeded_client: TestClient
    ) -> None:
        # O cliente que ja usava o autenticador continua com ele
        login_customer_with_2fa(seeded_client)
        with seeded_client.app.state.db_manager.session_factory() as db:
            db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL)).totp_last_step = None
            db.commit()
        reg = seeded_client.post("/api/v1/auth/2fa/rotate", json={"current_code": get_customer_totp_code()})
        assert reg.status_code == 200, reg.text
        r_body = reg.json()
        assert r_body["requires_2fa"] is True
        assert r_body["enrollment_required"] is True
        assert r_body["totp_qr_data_uri"].startswith("data:image/svg+xml")
        assert len(r_body["recovery_codes"]) == 8

        # Ativa usando codigo de recuperacao #1 (uso unico)
        rec_code_1 = r_body["recovery_codes"][0]
        verify = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": r_body["challenge_token"], "code": rec_code_1},
        )
        assert verify.status_code == 200
        assert seeded_client.get("/api/v1/auth/2fa/status").json()["remaining_recovery_codes"] == 7

        # Reutilizar o mesmo codigo de recuperacao #1 deve falhar; rotacionar exige codigo valido
        seeded_client.post("/api/v1/auth/logout")
        relogin = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_CUSTOMER_EMAIL, "password": TEST_CUSTOMER_PASSWORD},
        )
        ch = relogin.json()["challenge_token"]
        reuse = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": ch, "code": rec_code_1},
        )
        assert reuse.status_code == 401

        totp_now = compute_totp(r_body["totp_manual_secret"])
        ok_login = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": ch, "code": totp_now},
        )
        assert ok_login.status_code == 200

        # Rotaciona segredo 2FA
        rot = seeded_client.post(
            "/api/v1/auth/2fa/rotate",
            json={"current_code": compute_totp(r_body["totp_manual_secret"], for_time=int(time.time()) + 30)},
        )
        assert rot.status_code == 200
        rot_body = rot.json()
        assert rot_body["enrollment_required"] is True
        confirm_rot = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={
                "challenge_token": rot_body["challenge_token"],
                "code": compute_totp(rot_body["totp_manual_secret"]),
            },
        )
        assert confirm_rot.status_code == 200

    def test_admin_login_enforces_2fa_before_admin_panel(self, seeded_client: TestClient) -> None:
        # Login admin sem totp_code exige segundo fator
        step1 = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
        )
        assert step1.status_code == 200
        assert step1.json()["requires_2fa"] is True
        assert seeded_client.get("/admin", follow_redirects=False).status_code == 303

        # Admin /login HTML renderiza painel de 2FA sem exibir senha em claro
        admin_login_html = seeded_client.get("/admin/login").text
        assert 'data-step="twofa" hidden' in admin_login_html

        code = compute_totp(TEST_ADMIN_TOTP_SECRET)
        step2 = seeded_client.post(
            "/api/v1/auth/2fa/verify",
            json={"challenge_token": step1.json()["challenge_token"], "code": code},
        )
        assert step2.status_code == 200
        admin_resp = seeded_client.get("/admin")
        assert admin_resp.status_code == 200
        for elem_id in (
            'id="tab-btn-integrations"',
            'id="tab-btn-settings"',
            'id="tab-panel-integrations"',
            'id="tab-panel-settings"',
            'id="calendar-grid"',
            'id="orders-list"',
            'id="payments-list"',
            'id="mp-sim-form"',
            'id="assistant-mic"',
            'id="wuzapi-config-form"',
            'id="recipient-add-form"',
            'id="dispatch-logs-tbody"',
            'id="ai-models"',
            'id="ai-providers"',
            'id="admin-rotate-2fa-form"',
            'id="admin-2fa-rotate-qr"',
            'id="admin-2fa-rotate-download-btn"',
            'id="ws-favicon-form"',
        ):
            assert elem_id in admin_resp.text
        assert 'id="admin-2fa-rotate-codes"' not in admin_resp.text

        # Garante que integracoes ficam isoladas na aba Integracoes e 2FA em Configuracoes
        integrations_part, settings_part = admin_resp.text.split('id="tab-panel-settings"', 1)
        assert 'id="wuzapi-config-form"' in integrations_part
        assert "google-calendar-dev-card" not in admin_resp.text
        assert 'id="dispatch-logs-tbody"' in integrations_part
        assert 'id="gemini-status-card"' not in admin_resp.text
        assert 'id="admin-rotate-2fa-form"' in settings_part


class TestGoogleCalendarSmartScheduling:
    """Valida OAuth2, FreeBusy anti-conflito, criacao de evento, sync pos-agendamento e cancelamento."""

    def test_google_oauth_freebusy_booking_resync_and_cancel(self, tmp_path: Path) -> None:
        app = _make_integration_app(tmp_path)
        google_calls: list[tuple[str, str, dict[str, Any] | None]] = []
        event_state: dict[str, Any] = {
            "id": "gcal-ev-1001",
            "status": "confirmed",
            "start_iso": "2026-12-28T10:00:00-03:00",
            "end_iso": "2026-12-28T12:00:00-03:00",
            "htmlLink": "https://calendar.google.com/event?eid=alphatrix1001",
        }

        def google_handler(request: httpx.Request) -> httpx.Response:
            body_json = json.loads(request.content.decode("utf-8")) if request.content and request.headers.get("content-type", "").startswith("application/json") else None
            google_calls.append((request.method, str(request.url), body_json))
            url_str = str(request.url)

            if "oauth2.googleapis.com/token" in url_str:
                return httpx.Response(
                    200,
                    json={
                        "access_token": "google-access-token-secret",
                        "refresh_token": "google-refresh-token-secret",
                        "expires_in": 3600,
                        "scope": "https://www.googleapis.com/auth/calendar",
                    },
                )
            if "oauth2/v2/userinfo" in url_str:
                return httpx.Response(200, json={"email": "agenda.loja@alphatrix.local"})
            if url_str.endswith("/calendar/v3/freeBusy"):
                return httpx.Response(
                    200,
                    json={
                        "calendars": {
                            "primary": {
                                "busy": [
                                    {
                                        "start": "2026-12-28T12:00:00-03:00",
                                        "end": "2026-12-28T14:00:00-03:00",
                                    }
                                ]
                            }
                        }
                    },
                )
            if "/calendar/v3/calendars/primary/events/" in url_str and request.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "id": event_state["id"],
                        "status": event_state["status"],
                        "htmlLink": event_state["htmlLink"],
                        "start": {"dateTime": event_state["start_iso"]},
                        "end": {"dateTime": event_state["end_iso"]},
                    },
                )
            if "/calendar/v3/calendars/primary/events/" in url_str and request.method == "DELETE":
                event_state["status"] = "cancelled"
                return httpx.Response(204)
            if "/calendar/v3/calendars/primary/events" in url_str and request.method in {"POST", "PATCH"}:
                if body_json and body_json.get("start"):
                    event_state["start_iso"] = body_json["start"]["dateTime"]
                    event_state["end_iso"] = body_json["end"]["dateTime"]
                return httpx.Response(
                    200,
                    json={
                        "id": event_state["id"],
                        "htmlLink": event_state["htmlLink"],
                        "status": "confirmed",
                    },
                )
            return httpx.Response(404, json={"error": "unmatched mock url"})

        app.state.google_http_transport = httpx.MockTransport(google_handler)

        with TestClient(app) as client:
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)

            # Nao-admin bloqueado nas rotas de integracao
            assert client.get("/api/v1/admin/integrations/status").status_code == 401
            assert login_admin_with_2fa(client).status_code == 200

            # OAuth authorize & callback
            auth_resp = client.get("/api/v1/admin/integrations/google/authorize")
            assert auth_resp.status_code == 200
            auth_url = auth_resp.json()["authorize_url"]
            state_param = parse_qs(urlparse(auth_url).query)["state"][0]

            cb_resp = client.get(
                "/api/v1/admin/integrations/google/callback",
                params={"code": "fake-oauth-code", "state": state_param},
            )
            assert cb_resp.status_code == 200
            assert cb_resp.json()["connected"] is True
            assert cb_resp.json()["connected_email"] == "agenda.loja@alphatrix.local"

            # Tokens criptografados no banco (nunca em texto puro)
            with app.state.db_manager.session_factory() as db:
                conn = db.scalar(select(GoogleCalendarConnection))
                assert conn is not None
                assert "google-access-token-secret" not in conn.access_token_enc
                assert conn.refresh_token_enc and "google-refresh-token-secret" not in conn.refresh_token_enc

            # FreeBusy bloqueia janela das 12:00 ocupada na agenda Google
            slots = client.get("/api/v1/deliveries/slots", params={"date": "2026-12-28"}).json()
            assert slots["google_calendar_connected"] is True
            slot_12 = next(s for s in slots["all_slots"] if s["time"] == "12:00")
            assert slot_12["available"] is False
            assert slot_12["source"] == "google_calendar"

            blocked_book = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "target_date": "2026-12-28",
                    "slot_time": "12:00",
                    "company_name": "Transporte Conflitante",
                    "driver_name": "Paulo",
                },
            )
            assert blocked_book.status_code == 422

            # Agendamento na janela livre das 10:00 cria evento no Google Calendar com convite
            booked = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "target_date": "2026-12-28",
                    "slot_time": "10:00",
                    "company_name": "Fornecedor Alpha",
                    "driver_name": "Ricardo Alves",
                    "item_quantity": "20 caixas",
                    "supplier_email": "logistica@alpha.example",
                },
            )
            assert booked.status_code == 200
            bdata = booked.json()
            assert bdata["google_sync_status"] == "synced"
            assert bdata["google_event_link"] == "https://calendar.google.com/event?eid=alphatrix1001"
            assert "calendar.google.com" in bdata["confirmation_message"]

            event_post = next(
                body for _m, url, body in google_calls if url.endswith("/events?sendUpdates=all")
            )
            assert {"email": "logistica@alpha.example"} in event_post["attendees"]

            # Expiring access token auto-refreshes via refresh_token + sync reflete edicao direta do Google Calendar
            with app.state.db_manager.session_factory() as db:
                conn = db.scalar(select(GoogleCalendarConnection))
                assert conn is not None
                conn.token_expires_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
                db.commit()

            event_state["start_iso"] = "2026-12-28T14:00:00-03:00"
            event_state["end_iso"] = "2026-12-28T16:00:00-03:00"
            sync_res = client.post("/api/v1/admin/integrations/google/sync")
            assert sync_res.status_code == 200
            assert sync_res.json()["updated"] == 1
            assert sum(1 for _m, url, _b in google_calls if "oauth2.googleapis.com/token" in url) >= 2

            with app.state.db_manager.session_factory() as db:
                deliv = db.get(Delivery, bdata["delivery_id"])
                assert deliv is not None
                assert deliv.status == "rescheduled"
                assert deliv.scheduled_start.replace(tzinfo=timezone.utc) == datetime(
                    2026, 12, 28, 14, 0, tzinfo=timezone.utc
                )

            # Cancelamento remove evento do Google Calendar
            cancel_res = client.post(
                f"/api/v1/admin/integrations/deliveries/{bdata['delivery_id']}/cancel",
                json={"reason": "Remarcado com fornecedor"},
            )
            assert cancel_res.status_code == 200
            assert cancel_res.json()["status"] == "cancelled"
            assert event_state["status"] == "cancelled"


class TestWuzapiIntegrationAndRecipientRouting:
    """Valida Wuzapi config, QR code, destinatarios por evento, envio WhatsApp e webhook."""

    def test_wuzapi_pairing_recipient_routing_and_structured_agent_messages(
        self, tmp_path: Path
    ) -> None:
        app = _make_integration_app(tmp_path)
        sent_messages: list[dict[str, Any]] = []
        webhook_Registrations: list[dict[str, Any]] = []

        def wuzapi_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            assert request.headers.get("token") == "wuzapi-user-token-xyz"
            if path == "/webhook" and request.method == "POST":
                webhook_Registrations.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"code": 200, "data": {"Details": "Webhook set"}})
            if path == "/session/connect" and request.method == "POST":
                return httpx.Response(200, json={"code": 200, "data": {"details": "Connected"}})
            if path == "/session/status" and request.method == "GET":
                return httpx.Response(
                    200,
                    json={"data": {"Connected": True, "LoggedIn": False, "Jid": ""}},
                )
            if path == "/session/qr" and request.method == "GET":
                return httpx.Response(
                    200, json={"data": {"QRCode": "2@WUZAPI_MOCK_PAIRING_TOKEN_ABC"}}
                )
            if path == "/chat/send/text" and request.method == "POST":
                payload = json.loads(request.content.decode("utf-8"))
                sent_messages.append(payload)
                return httpx.Response(200, json={"code": 200, "data": {"Id": f"MSG-{len(sent_messages)}"}})
            if path == "/session/logout" and request.method == "POST":
                return httpx.Response(200, json={"code": 200})
            return httpx.Response(404, json={"error": "not found"})

        app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

        with TestClient(app) as client:
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)
                seed_verified_order(
                    db,
                    order_number="7721",
                    customer_name="Carla Souza",
                    customer_phone="11977772020",
                    product_sku="AX-001",
                    payment_method="Cartão de Crédito",
                )

            assert login_admin_with_2fa(client).status_code == 200

            # SSRF check bloqueia metadata IP
            bad_url = client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={
                    "base_url": "http://169.254.169.254",
                    "user_token": "wuzapi-user-token-xyz",
                },
            )
            assert bad_url.status_code == 422

            # Salva configuracao Wuzapi + criptografa tokens no banco
            cfg_res = client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={
                    "base_url": "http://wuzapi.local:8080",
                    "user_token": "wuzapi-user-token-xyz",
                    "webhook_secret": "hook-secret-123",
                },
            )
            assert cfg_res.status_code == 200
            assert cfg_res.json()["configured"] is True
            assert "wuzapi-user-token-xyz" not in cfg_res.text

            with app.state.db_manager.session_factory() as db:
                row = db.scalar(select(WuzapiConfig))
                assert row is not None
                assert "wuzapi-user-token-xyz" not in row.user_token_enc

            # Conecta sessao Wuzapi, registra webhook automatico e gera QR Code em SVG data URI
            conn_res = client.post("/api/v1/admin/integrations/wuzapi/connect")
            assert conn_res.status_code == 200
            assert conn_res.json()["qr_data_uri"].startswith("data:image/svg+xml")
            assert len(webhook_Registrations) == 1
            assert "/api/v1/webhooks/wuzapi" in webhook_Registrations[0]["webhookurl"]
            assert "token=" not in webhook_Registrations[0]["webhookurl"]

            # Cadastra destinatarios por papel no /admin
            r_sales = client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "sales_reservation",
                    "recipient_name": "Marcos Vendas",
                    "whatsapp_phone": "(11) 99999-1111",
                },
            )
            assert r_sales.status_code == 201
            r_ex = client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "exchange",
                    "recipient_name": "Paula Trocas",
                    "whatsapp_phone": "(11) 99999-2222",
                },
            )
            assert r_ex.status_code == 201
            r_mgr = client.post(
                "/api/v1/admin/integrations/recipients",
                json={
                    "event_type": "delivery_manager",
                    "recipient_name": "Roberto Gestor",
                    "whatsapp_phone": "(11) 99999-3333",
                },
            )
            assert r_mgr.status_code == 201

            # Sai do admin para testar fluxo publico como cliente/fornecedor
            client.post("/api/v1/auth/logout")

            # 1) Reserva pela venda -> notifica Responsavel de Vendas com nome, telefone, pagamento e produto
            resv_resp = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero reservar 2 unidades da AX-001 para receber em casa, meu nome é Lucas Mendes, telefone 11988881010, vou pagar no PIX"
                },
            )
            assert resv_resp.status_code == 200
            assert "RES-" in resv_resp.json()["response"]
            sales_dispatches = [m for m in sent_messages if m["Phone"] == "5511999991111"]
            assert len(sales_dispatches) == 1
            s_body = sales_dispatches[0]["Body"]
            assert "Pedido: Reserva para receber em casa" in s_body
            assert "Lucas Mendes" in s_body
            assert "11988881010" in s_body
            assert "Pelo site" in s_body
            assert "Cafeteira Italiana" in s_body

            # 2) Troca -> notifica Responsavel de Trocas com dados estruturados
            ex_resp = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero trocar a cafeteira AX-001, pedido 7721, meu nome é Carla Souza, telefone 11977772020, paguei no Cartão de Crédito, veio com defeito na tampa, vou dia 20/12 às 14h"
                },
            )
            assert ex_resp.status_code == 200
            assert "EXC-" in ex_resp.json()["response"]
            ex_dispatches = [m for m in sent_messages if m["Phone"] == "5511999992222"]
            assert len(ex_dispatches) == 1
            e_body = ex_dispatches[0]["Body"]
            assert "Pedido: Troca de produto\n\nCliente: Carla Souza\nTelefone: " in e_body
            assert "\n\nCódigo do Pedido: " in e_body and "\nMotivo: Veio com defeito na tampa\n" in e_body
            assert "\n\nAção: Conferir o produto" in e_body
            assert "Carla Souza" in e_body
            assert "11977772020" in e_body
            assert "7721" in e_body
            assert "Cartão de Crédito" in e_body

            # 3) Agendamento finalizado pelo fornecedor -> notifica Gestor
            deliv_resp = client.post(
                "/api/v1/deliveries/schedule",
                json={
                    "target_date": "2026-12-29",
                    "slot_time": "10:00",
                    "company_name": "Distribuidora Sul",
                    "driver_name": "Tiago Santos",
                    "item_quantity": "12 caixas",
                },
            )
            assert deliv_resp.status_code == 200
            mgr_dispatches = [m for m in sent_messages if m["Phone"] == "5511999993333"]
            assert len(mgr_dispatches) == 1
            m_body = mgr_dispatches[0]["Body"]
            assert "Distribuidora Sul" in m_body
            assert "Tiago Santos" in m_body
            assert "Nota Fiscal" in m_body

            with app.state.db_manager.session_factory() as db:
                logs = db.scalars(select(NotificationDispatchLog)).all()
                assert len(logs) >= 3
                assert all(log.status == "sent" for log in logs)

            # Pausar destinatario de vendas via /admin impede novo disparo para esse numero
            assert login_admin_with_2fa(client).status_code == 200
            sales_id = r_sales.json()["id"]
            tgl = client.patch(f"/api/v1/admin/integrations/recipients/{sales_id}/toggle")
            assert tgl.status_code == 200
            assert tgl.json()["is_active"] is False
            assert len(client.get("/api/v1/admin/integrations/dispatch-logs").json()["items"]) >= 3
            client.post("/api/v1/auth/logout")

            sent_before = len(sales_dispatches)
            client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero reservar 1 unidade da AX-005 para receber em casa, meu nome é Ana Paula, telefone 11955551234, pagamento PIX"
                },
            )
            assert len([m for m in sent_messages if m["Phone"] == "5511999991111"]) == sent_before

    def test_wuzapi_inbound_webhook_security_idempotency_and_reply(self, tmp_path: Path) -> None:
        app = _make_integration_app(tmp_path)
        outbound_replies: list[dict[str, Any]] = []

        def wuzapi_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/chat/send/text":
                outbound_replies.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"code": 200, "data": {"Id": "OUT-1"}})
            return httpx.Response(200, json={"data": {"Connected": True, "LoggedIn": True}})

        app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

        with TestClient(app) as client:
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)

            assert login_admin_with_2fa(client).status_code == 200
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={
                    "base_url": "http://wuzapi.local:8080",
                    "user_token": "tok-inbound",
                    "webhook_secret": "segredo-super-forte",
                },
            )
            client.post("/api/v1/auth/logout")

            sample_event = {
                "type": "Message",
                "event": {
                    "Info": {
                        "ID": "WAMID-ABC-999",
                        "Chat": "5511966664444@s.whatsapp.net",
                        "IsFromMe": False,
                    },
                    "Message": {"conversation": "Qual o preço da cafeteira AX-001?"},
                },
            }

            # Sem segredo ou segredo incorreto -> 401 Unauthorized
            unauth = client.post("/api/v1/webhooks/wuzapi", json=sample_event)
            assert unauth.status_code == 401
            wrong = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "errado"},
                json=sample_event,
            )
            assert wrong.status_code == 401

            # Evento valido processa no ChatService e responde cliente via Wuzapi
            ok_hook = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "segredo-super-forte"},
                json=sample_event,
            )
            assert ok_hook.status_code == 200
            h_data = ok_hook.json()
            assert h_data["status"] == "processed"
            assert h_data["reply_sent_via_wuzapi"] is True
            assert len(outbound_replies) == 1
            assert outbound_replies[0]["Phone"] == "5511966664444"
            assert "48.90" in outbound_replies[0]["Body"] or "48,90" in outbound_replies[0]["Body"]

            # Reentrega duplicada com mesmo ID -> idempotente (nao responde 2x)
            dup_hook = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "segredo-super-forte"},
                json=sample_event,
            )
            assert dup_hook.status_code == 200
            assert dup_hook.json()["status"] == "duplicate_ignored"
            assert len(outbound_replies) == 1

            # Mensagem IsFromMe=True ou de grupo e ignorada com seguranca
            self_hook = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "segredo-super-forte"},
                json={
                    "type": "Message",
                    "event": {
                        "Info": {"ID": "WAMID-SELF", "Chat": "5511966664444@s.whatsapp.net", "IsFromMe": True},
                        "Message": {"conversation": "oi"},
                    },
                },
            )
            assert self_hook.json()["status"] == "ignored"
            with app.state.db_manager.session_factory() as db:
                assert len(db.scalars(select(WebhookProcessedEvent)).all()) == 1

    def test_wuzapi_one_click_provision_creates_user_webhook_and_qr(self, tmp_path: Path) -> None:
        app = _make_integration_app(tmp_path)
        # Sem o token do .env de quem roda o teste: aqui o sistema precisa gerar um novo
        app.state.settings.wuzapi_user_token = None
        created_users: list[dict[str, Any]] = []
        created_hooks: list[dict[str, Any]] = []

        def wuzapi_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/admin/users" and request.method == "POST":
                assert request.headers.get("Authorization") == "adm-token-local-test"
                payload = json.loads(request.content.decode("utf-8"))
                created_users.append(payload)
                return httpx.Response(201, json={"code": 201, "data": {"name": payload["name"]}})
            if path == "/webhook" and request.method == "POST":
                created_hooks.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"code": 200})
            if path == "/session/connect" and request.method == "POST":
                return httpx.Response(200, json={"code": 200})
            if path == "/session/status" and request.method == "GET":
                return httpx.Response(200, json={"data": {"Connected": True, "LoggedIn": False}})
            if path == "/session/qr" and request.method == "GET":
                return httpx.Response(200, json={"data": {"QRCode": "2@ONE_CLICK_QR_TOKEN"}})
            return httpx.Response(404)

        app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

        with TestClient(app) as client:
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)
            assert login_admin_with_2fa(client).status_code == 200

            prov = client.post(
                "/api/v1/admin/integrations/wuzapi/provision",
                json={
                    "base_url": "http://wuzapi.local:8080",
                    "admin_token": "adm-token-local-test",
                },
            )
            assert prov.status_code == 200
            pdata = prov.json()
            assert pdata["configured"] is True
            assert pdata["connected"] is True
            assert pdata["qr_data_uri"].startswith("data:image/svg+xml")
            assert len(created_users) == 1
            assert created_users[0]["token"].startswith("ax_")
            assert len(created_hooks) == 1
            assert created_hooks[0]["webhookurl"].endswith("/api/v1/webhooks/wuzapi")
            assert "?token=" not in created_hooks[0]["webhookurl"]

            # Query string ?token= nao deve ser aceita no webhook (segredo nao vaza em URL/logs)
            q_reject = client.post(
                "/api/v1/webhooks/wuzapi?token=whk_fake",
                json={"type": "Connected"},
            )
            assert q_reject.status_code == 401

    def test_wuzapi_autofill_connected_and_unconfigured_owner_fallback(self, tmp_path: Path) -> None:
        app = _make_integration_app(tmp_path)
        sent_messages: list[dict[str, Any]] = []

        def wuzapi_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/chat/send/text":
                sent_messages.append(json.loads(request.content.decode("utf-8")))
                return httpx.Response(200, json={"code": 200, "data": {"Id": f"MSG-{len(sent_messages)}"}})
            if path == "/session/status":
                return httpx.Response(
                    200,
                    json={"data": {"Connected": True, "LoggedIn": True, "JID": "5511999990001@s.whatsapp.net"}},
                )
            return httpx.Response(200, json={"code": 200})

        app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

        with TestClient(app) as client:
            with app.state.db_manager.session_factory() as db:
                seed_database(db, settings=app.state.settings)
                seed_verified_order(
                    db,
                    order_number="9012",
                    customer_name="Cliente Teste",
                    customer_phone="11999990001",
                    product_sku="AX-001",
                    payment_method="PIX",
                )
                seed_verified_order(
                    db,
                    order_number="9099",
                    customer_name="Lucas Alves",
                    customer_phone="11977778888",
                    product_sku="AX-001",
                    payment_method="Dinheiro",
                )

            assert login_admin_with_2fa(client).status_code == 200
            assert (
                client.put(
                    "/api/v1/admin/integrations/wuzapi/config",
                    json={
                        "base_url": "http://wuzapi.local:8080",
                        "user_token": "tok-connected",
                        "webhook_secret": "sec-connected",
                    },
                ).status_code
                == 200
            )
            assert client.get("/api/v1/admin/integrations/wuzapi/status").status_code == 200
            client.post("/api/v1/auth/logout")

            # 0 destinatarios cadastrados manualmente -> troca ainda notifica o WhatsApp pareado da loja
            ex1 = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero trocar a cafeteira AX-001, pedido 9012, meu nome é Cliente Teste, telefone 11999990001, paguei no PIX, veio com defeito na alça, amanhã às 14h"
                },
            )
            assert ex1.status_code == 200
            assert "EXC-" in ex1.json()["response"]
            assert any(m["Phone"] == "5511999990001" and "EXC-" in m["Body"] for m in sent_messages)

            # Botao 1-clique preenche os setores sem numero com o WhatsApp pareado
            assert login_admin_with_2fa(client).status_code == 200
            auto = client.post("/api/v1/admin/integrations/recipients/auto-fill-connected")
            assert auto.status_code == 200
            adata = auto.json()
            assert adata["phone"] == "5511999990001"
            assert set(adata["created_event_types"]) >= {"sales_reservation", "exchange", "delivery_manager"}

            # Pausar "exchange" bloqueia envio sem acionar fallback automatico
            ex_rec = next(r for r in adata["items"] if r["event_type"] == "exchange")
            assert client.patch(f"/api/v1/admin/integrations/recipients/{ex_rec['id']}/toggle").status_code == 200
            client.post("/api/v1/auth/logout")

            sent_before = len(sent_messages)
            ex2 = client.post(
                "/api/v1/chat/message",
                json={
                    "message": "Quero trocar a cafeteira AX-001, pedido 9099, meu nome é Lucas Alves, telefone 11977778888, pagamento Dinheiro, parou de ligar, amanhã às 15h"
                },
            )
            assert ex2.status_code == 200
            assert len(sent_messages) == sent_before

            # Evento peer sync do Wuzapi e ignorado de forma segura
            peer = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "sec-connected"},
                json={
                    "type": "Message",
                    "event": {
                        "Info": {
                            "ID": "PEER-SYNC-1",
                            "Chat": "100000000000001@lid",
                            "Category": "peer",
                            "IsFromMe": False,
                        },
                        "Message": {"conversation": "sync"},
                    },
                },
            )
            assert peer.status_code == 200
            assert peer.json()["status"] == "ignored"


class _SpyConversationalLlm(BaseChatModel):
    """Spy LLM verifying Gemini conversational synthesis across all specialist agents."""

    calls: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "spy-conversational-llm"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "_SpyConversationalLlm":
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        joined = "\n".join(str(m.content) for m in messages)
        self.calls.append(joined)

        if "Extraia dados informados" in joined:
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="{}"))])

        if "Orchestrator Agent" in joined and "assigned_agent" in joined:
            is_reserve = "reservar" in joined.lower()
            payload = {
                "intent": "sales_reservation" if is_reserve else "casual_greeting",
                "assigned_agent": "sales" if is_reserve else "operation_info",
                "confidence": 0.9,
                "requires_human_handoff": False,
                "handoff_reason": None,
                "handoff_priority": "low",
            }
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content=json.dumps(payload)))]
            )

        if "atendente do setor de trocas" in joined:
            if "EXC-" in joined:
                import re as _re
                m = _re.search(r"(EXC-\d+-[A-Z0-9]+)", joined)
                proto = m.group(1) if m else "EXC-TEST"
                reply = (
                    f"Tudo certo, Jeff! Já registrei sua troca no protocolo {proto}. "
                    "Pode ir até a loja levando o produto na embalagem original, sem marcas de uso, e com a nota fiscal para a perícia presencial."
                )
            else:
                reply = (
                    "Claro, te ajudo com a troca agora mesmo! Me informa por gentileza o número do pedido, seu nome completo, WhatsApp com DDD e como foi pago."
                )
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        if "recebimento de mercadorias" in joined:
            reply = "Combinado! Abri o calendário abaixo para você escolher uma janela exclusiva de 2 em 2 horas e só não esqueça a Nota Fiscal."
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        if "atendente de RH / recrutamento" in joined:
            if "banco de talentos" in joined and "Cadastro #" in joined:
                reply = (
                    "Obrigado pelos dados! Seu perfil profissional foi salvo no nosso banco de talentos. No momento não temos vaga imediata, mas avisaremos quando abrir."
                )
            else:
                reply = "Que bom seu interesse! Me diga seu nome completo e sua experiência com estoque, vendas ou atendimento."
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        if "hesitou, achou caro" in joined:
            reply = "Sem problemas! Se quiser gastar menos, separei uma opção parecida e mais em conta em estoque para você avaliar."
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        if "confirmando que a reserva foi concluída" in joined:
            import re as _re
            m = _re.search(r"(RES-\d+-[A-Z0-9]+)", joined)
            code = m.group(1) if m else "RES-TEST"
            reply = f"Reserva {code} confirmada! Seu produto já está separado para retirada e pagamento na loja."
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        if "fechando uma reserva" in joined:
            reply = "Claro, posso reservar essa cafeteira para você retirar na loja! Me informa seu nome completo, WhatsApp com DDD e a forma de pagamento."
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=reply))])

        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(content="Por nada! Sempre que precisar da ALPHATRIX, estou por aqui para ajudar.")
                )
            ]
        )


def test_all_specialists_use_conversational_llm_and_ack_after_exchange_never_restarts_form(
    tmp_path: Path,
) -> None:
    app = _make_integration_app(tmp_path)
    spy_llm = _SpyConversationalLlm()
    app.state.chat_service = ChatService(
        settings=app.state.settings,
        rag_service=app.state.rag_service,
        llm=spy_llm,
        use_configured_llm=True,
    )

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)
            seed_verified_order(
                db,
                order_number="101010",
                customer_name="Luiz",
                customer_phone="11999990001",
                product_sku="AX-001",
                payment_method="PIX",
            )

        # Troca multi-turno -> usa LLM na coleta e na confirmacao, sem colar boilerplate de Registro interno
        t1 = client.post("/api/v1/chat/message", json={"message": "Quero trocar um produto com defeito"})
        assert t1.status_code == 200
        assert "te ajudo com a troca" in t1.json()["response"].lower()
        sid = t1.json()["session_id"]

        t2 = client.post(
            "/api/v1/chat/message",
            json={
                "session_id": sid,
                "message": "Pedido 101010, Nome Luiz, telefone 11999990001, paguei no PIX, cafeteira AX-001 veio com defeito, posso ir amanhã às 14h",
            },
        )
        assert t2.status_code == 200
        d2 = t2.json()
        assert d2["requires_human_handoff"] is True
        assert "EXC-" in d2["response"]
        assert "Registro de encaminhamento interno" not in d2["response"]

        # Dizer "ok" logo apos encerrar troca NAO reinicia formulario de troca
        ack = client.post("/api/v1/chat/message", json={"session_id": sid, "message": "ok"})
        assert ack.status_code == 200
        assert ack.json()["assigned_agent"] == "operation_info"
        assert "preciso confirmar alguns dados" not in ack.json()["response"].lower()

        # Recebimento e Recrutamento tambem usam o LLM conversacional
        deliv = client.post("/api/v1/chat/message", json={"message": "Preciso agendar entrega de mercadoria"})
        assert deliv.status_code == 200
        assert "calendário abaixo" in deliv.json()["response"].lower()

        rec = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero deixar currículo para vaga de vendas, meu nome é Bruno Lima, já trabalhei com vendas e estoque"
            },
        )
        assert rec.status_code == 200
        assert "DISC" not in rec.json()["response"]
        assert "Eneagrama" not in rec.json()["response"]
        assert "banco de talentos" in rec.json()["response"].lower()

        # Down-sell comercial tambem passa pelo LLM conversacional
        down = client.post(
            "/api/v1/chat/message",
            json={"message": "Achei muito caro a cafeteira AX-001, quero algo mais barato"},
        )
        assert down.status_code == 200
        assert "mais em conta" in down.json()["response"].lower()

        # Reserva multi-turno funciona com LLM ativo sem depender do Google Calendar
        resv1 = client.post(
            "/api/v1/chat/message",
            json={"message": "Quero reservar 1 unidade da Cafeteira Italiana AX-001 para receber em casa"},
        )
        assert resv1.status_code == 200
        assert "nome completo" in resv1.json()["response"].lower()
        res_sid = resv1.json()["session_id"]

        resv2 = client.post(
            "/api/v1/chat/message",
            json={
                "session_id": res_sid,
                "message": "Meu nome é Paula Souza, telefone 11999990001, pagamento PIX",
            },
        )
        assert resv2.status_code == 200
        assert "RES-" in resv2.json()["response"]

        # Iniciar segunda troca na mesma sessao NAO reaproveita dados da primeira troca concluida
        ex_new = client.post(
            "/api/v1/chat/message",
            json={"session_id": sid, "message": "Quero solicitar uma troca de produto"},
        )
        assert ex_new.status_code == 200
        assert ex_new.json()["requires_human_handoff"] is False

        assert len(spy_llm.calls) >= 8


def test_human_handoff_captures_whatsapp_phone_silently_and_formats_all_messages_cleanly(
    tmp_path: Path,
) -> None:
    app = _make_integration_app(tmp_path)
    sent_messages: list[dict[str, Any]] = []

    def wuzapi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/send/text":
            sent_messages.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 200, "data": {"Id": f"OUT-{len(sent_messages)}"}})
        return httpx.Response(200, json={"data": {"Connected": True, "LoggedIn": True}})

    app.state.wuzapi_http_transport = httpx.MockTransport(wuzapi_handler)

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)
            seed_verified_order(
                db,
                order_number="564567",
                customer_name="Luiz",
                customer_phone="11999999999",
                product_sku="AX-001",
                payment_method="PIX",
            )

        assert login_admin_with_2fa(client).status_code == 200
        client.put(
            "/api/v1/admin/integrations/wuzapi/config",
            json={
                "base_url": "http://wuzapi.local:8080",
                "user_token": "tok-handoff",
                "webhook_secret": "sec-handoff",
            },
        )
        client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "human_handoff",
                "recipient_name": "Equipe Humana",
                "whatsapp_phone": "(11) 98888-4444",
            },
        )
        client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "sales_reservation",
                "recipient_name": "Vendedor Loja",
                "whatsapp_phone": "(11) 98888-5555",
            },
        )
        client.post(
            "/api/v1/admin/integrations/recipients",
            json={
                "event_type": "exchange",
                "recipient_name": "Equipe Trocas",
                "whatsapp_phone": "(11) 98888-6666",
            },
        )
        client.post("/api/v1/auth/logout")

        # Cliente pede atendimento humano via webhook WhatsApp (numero capturado sem perguntar)
        hook = client.post(
            "/api/v1/webhooks/wuzapi",
            headers={"X-Wuzapi-Webhook-Secret": "sec-handoff"},
            json={
                "type": "Message",
                "event": {
                    "Info": {
                        "ID": "WAMID-HANDOFF-1",
                        "Chat": "5511966664444@s.whatsapp.net",
                        "IsFromMe": False,
                    },
                    "Message": {"conversation": "Estou com um problema e quero falar com humano"},
                },
            },
        )
        assert hook.status_code == 200
        hdata = hook.json()
        assert hdata["reply"] == "Tudo bem, vou te passar para um atendente humano."

        # Equipe de atendimento humano recebeu o aviso estruturado linha por linha com o WhatsApp capturado
        human_alerts = [m for m in sent_messages if m["Phone"] == "5511988884444"]
        assert len(human_alerts) == 1
        alert_body = human_alerts[0]["Body"]
        assert "ATENDIMENTO HUMANO" in alert_body
        assert "5511966664444" not in alert_body and "número de final 4444" in alert_body
        assert "[" not in alert_body and "]" not in alert_body and "*" not in alert_body and "#" not in alert_body

        # Mensagem de GRUPO (com SenderAlt pessoal de um admin) ou @newsletter e BLOQUEADA sem enviar DM a ninguem
        sent_count_before_group = len(sent_messages)
        for bad_event in (
            {
                "type": "Message",
                "event": {
                    "Info": {
                        "ID": "GRP-LEAK-1",
                        "Chat": "120363000000000001@g.us",
                        "Sender": "100000000000002@lid",
                        "SenderAlt": "5511999990002@s.whatsapp.net",
                        "IsGroup": True,
                        "IsFromMe": False,
                    },
                    "Message": {"conversation": "Perfume promocional R$ 199"},
                },
            },
            {
                "type": "Message",
                "event": {
                    "Info": {
                        "ID": "GRP-LEAK-2",
                        "Chat": "120363000000000001@g.us",
                        "SenderAlt": "5511999990003@s.whatsapp.net",
                        "IsGroup": False,
                        "IsFromMe": False,
                    },
                    "Message": {"conversation": "Outro link de oferta no grupo"},
                },
            },
            {
                "type": "Message",
                "event": {
                    "Info": {
                        "ID": "NEWS-1",
                        "Chat": "120363999999@newsletter",
                        "IsFromMe": False,
                    },
                    "Message": {"conversation": "Aviso canal"},
                },
            },
        ):
            grp_res = client.post(
                "/api/v1/webhooks/wuzapi",
                headers={"X-Wuzapi-Webhook-Secret": "sec-handoff"},
                json=bad_event,
            )
            assert grp_res.status_code == 200
            assert grp_res.json()["status"] == "ignored"
        assert len(sent_messages) == sent_count_before_group

        # Troca incompleta sem produto/motivo/horario NAO dispara WhatsApp; com 'Nome Luiz' limpa prefixo 'Nome'
        ex_incomplete = client.post(
            "/api/v1/chat/message",
            json={"message": "Quero solicitar troca, pedido 564567, Nome Luiz, 11999999999, pix"},
        )
        assert ex_incomplete.status_code == 200
        assert ex_incomplete.json()["requires_human_handoff"] is False
        ex_sid = ex_incomplete.json()["session_id"]

        ex_done = client.post(
            "/api/v1/chat/message",
            json={
                "session_id": ex_sid,
                "message": "O produto é a cafeteira AX-001, motivo: não esquenta a água, vou levar amanhã às 14h",
            },
        )
        assert ex_done.status_code == 200
        assert ex_done.json()["requires_human_handoff"] is True
        ex_alerts = [m for m in sent_messages if m["Phone"] == "5511988886666"]
        assert len(ex_alerts) == 1
        ex_body = ex_alerts[0]["Body"]
        assert "Cliente: Luiz\n" in ex_body
        assert "Cliente: Nome Luiz" not in ex_body
        assert "\nProduto: Cafeteira" in ex_body
        assert "\nMotivo: não esquenta a água\n".lower() in ex_body.lower()
        assert "\nVisita à loja: Amanhã às 14h\n" in ex_body
        assert "\nFoto do produto: Não enviada\n" in ex_body
        assert "defeito de fábrica" in ex_body and "mau uso" in ex_body

        # Relogio oficial de Brasilia (America/Sao_Paulo) responde hora correta e agenda usa -03:00
        from app.timezone_utils import now_brasilia
        brt_now = now_brasilia()
        clock_resp = client.post("/api/v1/chat/message", json={"message": "Que horas são agora?"})
        assert clock_resp.status_code == 200
        assert clock_resp.json()["assigned_agent"] == "operation_info"
        assert brt_now.strftime("%H:") in clock_resp.json()["response"]
        assert brt_now.strftime("%d/%m/%Y") in clock_resp.json()["response"]

        # Reserva gera mensagem linha por linha limpa sem colchetes ou marcadores
        resv = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 cafeteira AX-001 para receber em casa, meu nome é Maria Silva, telefone 11977771111, pagamento PIX"
            },
        )
        assert resv.status_code == 200
        sales_alerts = [m for m in sent_messages if m["Phone"] == "5511988885555"]
        assert len(sales_alerts) == 1
        sbody = sales_alerts[0]["Body"]
        assert "Pedido: Reserva para receber em casa" in sbody
        assert "[" not in sbody and "]" not in sbody and "*" not in sbody and "#" not in sbody

        # Frase natural "retirar na loja" aciona a reserva: com conta, avisa vendas; sem conta, pede para entrar
        natural_resv = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero retirar na loja 1 cafeteira AX-001, meu nome é João Lima, telefone 11966664444, dinheiro"
            },
        )
        assert "/login" in natural_resv.json()["response"]
        assert login_customer_with_2fa(client).status_code == 200
        natural_resv = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero retirar na loja 1 cafeteira AX-001, meu nome é João Lima, telefone 11966664444, dinheiro"
            },
        )
        assert natural_resv.status_code == 200
        assert "RES-" in natural_resv.json()["response"]
        sales_alerts_after_nat = [m for m in sent_messages if m["Phone"] == "5511988885555"]
        assert len(sales_alerts_after_nat) == 2

        # Finalizar compra na sacola (Retirada na Loja) notifica o setor de Vendas no WhatsApp sem frete
        caf = client.get("/api/v1/products/AX-001").json()
        assert client.post("/api/v1/cart/items", json={"product_id": caf["id"], "quantity": 1}).status_code == 200
        assert login_customer_with_2fa(client).status_code == 200
        # Validacao 422 explica exatamente qual campo falhou (nunca apenas "Request validation failed")
        bad_pickup = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Carla Mendes",
                "customer_phone": "123",
                "payment_method": "pickup_pix",
            },
        )
        assert bad_pickup.status_code == 422
        bad_msg = bad_pickup.json()["error"]["message"]
        assert "Request validation failed" not in bad_msg
        assert "telefone" in bad_msg.lower()

        pickup_chk = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Carla Mendes",
                "customer_phone": "11955557777",
                "payment_method": "pickup_pix",
                "notes": "Retiro hoje à tarde",
            },
        )
        assert pickup_chk.status_code == 201
        chk_body = pickup_chk.json()
        assert chk_body["shipping_fee"] == "0.00"
        assert chk_body["payment_status"] == "pay_on_pickup"
        assert chk_body["staff_notification"]["wuzapi_sent_count"] >= 1
        sales_alerts_after_chk = [m for m in sent_messages if m["Phone"] == "5511988885555"]
        assert len(sales_alerts_after_chk) == 3
        assert "Carla Mendes" in sales_alerts_after_chk[-1]["Body"]
        assert "11955557777" in sales_alerts_after_chk[-1]["Body"]
        assert "Pedido: Reserva para retirada na loja" in sales_alerts_after_chk[-1]["Body"]
        client.post("/api/v1/auth/logout")

        # Ditagem por voz de descricao no admin (RBAC + erro explicito sem API KEY + sucesso com transcricao)
        wav_stub = (
            b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
            b"\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
        )
        assert (
            client.post(
                "/api/v1/admin/website/products/transcribe-description",
                files={"file": ("desc.wav", wav_stub, "audio/wav")},
            ).status_code
            == 401
        )
        assert login_admin_with_2fa(client).status_code == 200
        no_key_stt = client.post(
            "/api/v1/admin/website/products/transcribe-description",
            files={"file": ("desc.wav", wav_stub, "audio/wav")},
        )
        assert no_key_stt.status_code == 500
        assert "GOOGLE_API_KEY" in no_key_stt.json()["error"]["message"]

        ok_stt = client.post(
            "/api/v1/admin/website/products/transcribe-description",
            files={"file": ("desc.wav", wav_stub, "audio/wav")},
            data={"transcript_hint": "Cafeteira em aluminio polido para 3 xicaras, cabo termico"},
        )
        assert ok_stt.status_code == 200
        assert "aluminio polido" in ok_stt.json()["transcript"].lower()
