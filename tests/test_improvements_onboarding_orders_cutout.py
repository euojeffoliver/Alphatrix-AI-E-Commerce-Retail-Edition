"""Testes para onboarding/health overview, status de pedido com WhatsApp, lembrete de reserva e recorte modular."""

from __future__ import annotations

import json
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.base import utc_now
from app.database.models import NotificationDispatchLog, Reservation
from app.main import create_app
from app.rag.chains import apply_inventory_safety_buffer
from app.services.image_cutout_service import standardize_product_image
from app.services.operations_service import notify_expiring_reservations
from tests.seed_fixtures import login_admin_with_2fa, register_customer_with_2fa, seed_database


def _make_app(tmp_path: Path) -> tuple[FastAPI, list[dict[str, Any]]]:
    data_dir = tmp_path / "improv_data"
    settings = Settings(
        app_env="testing",
        debug=True,
        database_url=f"sqlite:///{data_dir / 'app.db'}",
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
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/session/status":
            return httpx.Response(
                200,
                json={"data": {"Connected": True, "LoggedIn": True, "JID": "5511999990000@s.whatsapp.net"}},
            )
        if request.url.path == "/chat/send/text":
            sent.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 200, "data": {"Id": f"MSG-{len(sent)}"}})
        return httpx.Response(200, json={"code": 200})

    app.state.wuzapi_http_transport = httpx.MockTransport(handler)
    return app, sent


def test_health_overview_order_status_notification_and_expiring_reminder(tmp_path: Path) -> None:
    app, sent = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db)

        assert login_admin_with_2fa(client).status_code == 200
        assert (
            client.put(
                "/api/v1/admin/integrations/wuzapi/config",
                json={"base_url": "http://wuzapi.local:8080", "user_token": "tok-improv"},
            ).status_code
            == 200
        )

        # 1) Health overview / onboarding
        hv = client.get("/api/v1/admin/health-overview")
        assert hv.status_code == 200, hv.text
        hdata = hv.json()
        assert hdata["onboarding"]["total"] == 4
        assert hdata["ecosystem_kpis"]["products_count"] == 10
        assert hdata["integrations"]["whatsapp_configured"] is True

        # 2) Cria cliente + pedido + atualiza status com notificacao WhatsApp
        reg_resp, ver_resp = register_customer_with_2fa(
            client,
            {
                "full_name": "Marcos Status",
                "email": "marcos.status@alphatrix.local",
                "password": f"Mar!{secrets.token_hex(6)}9",
                "phone": "11944443333",
            },
        )
        assert reg_resp.status_code == 201 and ver_resp.status_code == 200
        prod = client.get("/api/v1/products/AKI-001").json()
        assert client.post("/api/v1/cart/items", json={"product_id": prod["id"], "quantity": 1}).status_code == 200
        chk = client.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Marcos Status",
                "customer_phone": "11944443333",
                "payment_method": "pickup_pix",
            },
        )
        assert chk.status_code == 201, chk.text
        order_num = chk.json()["order_number"]

        # Garante que cliente NAO consegue alterar status de pedido (RBAC / OWASP A01)
        forbidden = client.patch(
            f"/api/v1/admin/orders/{order_num}/status",
            json={"status": "shipped", "notify_customer": True},
        )
        assert forbidden.status_code == 403

        # Reloga como admin e atualiza o status com notificacao WhatsApp
        assert login_admin_with_2fa(client).status_code == 200
        sent.clear()
        upd = client.patch(
            f"/api/v1/admin/orders/{order_num}/status",
            json={"status": "shipped", "notify_customer": True},
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["status"] == "shipped"
        assert upd.json()["status_label"] == "Saiu para entrega"
        assert upd.json()["customer_notified"] is True
        assert any("Saiu para entrega" in m["Body"] for m in sent)

        # 3) Lembrete idempotente de reserva prestes a expirar (<= 2 min)
        resv_chat = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Quero reservar 1 unidade da AKI-002, meu nome é Marcos Status, telefone 11944443333, pagamento PIX"
            },
        )
        assert resv_chat.status_code == 200
        with app.state.db_manager.session_factory() as db:
            r_row = db.scalar(select(Reservation).order_by(Reservation.id.desc()))
            assert r_row is not None
            r_code = r_row.reservation_code
            r_row.expires_at = utc_now() + timedelta(seconds=90)
            db.commit()

        sent.clear()
        with app.state.db_manager.session_factory() as db:
            first = notify_expiring_reservations(
                db,
                settings=app.state.settings,
                transport=app.state.wuzapi_http_transport,
            )
            second = notify_expiring_reservations(
                db,
                settings=app.state.settings,
                transport=app.state.wuzapi_http_transport,
            )
            logs = db.scalars(
                select(NotificationDispatchLog).where(
                    NotificationDispatchLog.event_type == "reservation_expiring",
                    NotificationDispatchLog.reference_code == r_code,
                )
            ).all()
        assert first["reminded_count"] == 1
        assert second["reminded_count"] == 0
        assert len(logs) == 1
        assert any("LEMBRETE DE RESERVA" in m["Body"] for m in sent)


def test_cutout_service_and_rag_safety_buffer_unit() -> None:
    raw = b"\x89PNG\r\n\x1a\nfake"
    res = standardize_product_image(raw, original_extension=".png", original_content_type="image/png")
    assert res.content == raw
    assert res.status in {"skipped_no_pillow", "error_fallback"}

    assert apply_inventory_safety_buffer("Disponivel: 10 unidades") == "Disponivel: 9 unidades"
    assert apply_inventory_safety_buffer("Produto AKI-010 | R$ 49,90 | Estoque: 10 | 500ml") == (
        "Produto AKI-010 | R$ 49,90 | Estoque: 9 | 500ml"
    )
    assert apply_inventory_safety_buffer("1 unidade") == "0 unidade"
