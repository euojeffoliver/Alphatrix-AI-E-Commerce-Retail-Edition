"""Ataques contra a conta recebedora: troca sem 2FA, sessao alheia, state invalido e webhook falso."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.database.models import AuditLog, MercadoPagoConnection
from app.services import mercadopago_service as mp
from app.services.security import encrypt_secret
from tests.seed_fixtures import (
    get_admin_totp_code,
    login_admin_with_2fa,
    login_customer_with_2fa,
    unlock_mercadopago,
)

API = "/api/v1/admin/integrations/mercadopago"
WEBHOOK = "/api/v1/webhooks/mercadopago"
OWNER_ID = "501"
MUTATIONS = [
    ("GET", "/authorize", None),
    ("POST", "/connect-sandbox", {}),
    ("POST", "/connect-token", {"access_token": "APP_USR-atacante", "code": "123456"}),
    ("PUT", "/settings", {"checkout_enabled": False}),
    ("POST", "/disconnect", None),
]


@pytest.fixture()
def shop(seeded_client: TestClient) -> Iterator[TestClient]:
    """Loja que ja recebe na conta 501; a API falsa conecta sempre a conta 666."""
    app = seeded_client.app
    app.state.settings.mercadopago_client_id = "app-teste"
    app.state.settings.mercadopago_client_secret = SecretStr("segredo-teste")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "APP_USR-666", "user_id": 666})
        return httpx.Response(200, json={"id": 666})

    app.state.mercadopago_http_transport = httpx.MockTransport(handler)
    with app.state.db_manager.session_factory() as db:
        db.add(
            MercadoPagoConnection(
                connection_mode="production_token",
                mp_user_id=OWNER_ID,
                sandbox_enabled=False,
                access_token_enc=encrypt_secret("APP_USR-501", app.state.settings),
            )
        )
        db.commit()
    yield seeded_client


def _receiver(client: TestClient) -> str | None:
    with client.app.state.db_manager.session_factory() as db:
        conn = mp.get_active_mp_connection(db)
        return conn.mp_user_id if conn and conn.checkout_enabled else None


def _call(client: TestClient, method: str, path: str, body: dict | None) -> httpx.Response:
    return client.request(method, f"{API}{path}", json=body)


def _start_oauth(client: TestClient) -> str:
    response = client.get(f"{API}/authorize")
    assert response.status_code == 200, response.text
    return parse_qs(urlparse(response.json()["authorize_url"]).query)["state"][0]


def _callback(client: TestClient, state: str) -> int:
    return client.get(f"{API}/callback", params={"code": "codigo", "state": state}).status_code


@pytest.mark.parametrize(("method", "path", "body"), MUTATIONS)
def test_mutations_require_session_admin_and_fresh_2fa(
    shop: TestClient, method: str, path: str, body: dict | None
) -> None:
    assert _call(shop, method, path, body).status_code == 401
    login_customer_with_2fa(shop)
    assert _call(shop, method, path, body).status_code == 403
    shop.cookies.clear()
    login_admin_with_2fa(shop)
    blocked = _call(shop, method, path, body)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["details"]["code"] == "MERCADOPAGO_2FA_REQUIRED"
    assert _receiver(shop) == OWNER_ID


def test_login_code_cannot_be_reused_to_unlock(shop: TestClient) -> None:
    """Um unico codigo capturado nao pode abrir a sessao e tambem liberar a troca de conta."""
    code = get_admin_totp_code()
    from tests.seed_fixtures import ADMIN_LOGIN_PAYLOAD

    challenge = shop.post("/api/v1/auth/login", json=ADMIN_LOGIN_PAYLOAD).json()["challenge_token"]
    verified = shop.post(
        "/api/v1/auth/2fa/verify", json={"challenge_token": challenge, "code": code}
    )
    assert verified.status_code == 200
    assert shop.post(f"{API}/2fa/unlock", json={"code": code}).status_code == 401


def test_unlock_does_not_work_in_another_session(shop: TestClient) -> None:
    login_admin_with_2fa(shop)
    unlock_mercadopago(shop)
    stolen = shop.cookies["alphatrix_mp_2fa"]
    assert shop.get(f"{API}/2fa/status").json()["unlocked"] is True

    shop.cookies.clear()
    login_admin_with_2fa(shop)
    replay = shop.put(
        f"{API}/settings",
        json={"checkout_enabled": False},
        headers={"X-MercadoPago-2FA-Token": stolen},
    )
    assert replay.status_code == 403
    assert _receiver(shop) == OWNER_ID


def test_oauth_state_is_single_use_and_audited(shop: TestClient) -> None:
    login_admin_with_2fa(shop)
    unlock_mercadopago(shop)
    state = _start_oauth(shop)
    assert _callback(shop, "forjado") == 403
    assert _callback(shop, state[:-3] + "AAA") == 403
    assert _receiver(shop) == OWNER_ID

    assert _callback(shop, state) == 200
    assert _receiver(shop) == "666"
    assert _callback(shop, state) == 403

    with shop.app.state.db_manager.session_factory() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "mercadopago.oauth_connected"))
        assert log.before_json["mp_user_id"] == OWNER_ID
        assert log.after_json["mp_user_id"] == "666"


def test_oauth_state_from_another_session_is_rejected(shop: TestClient) -> None:
    login_admin_with_2fa(shop)
    unlock_mercadopago(shop)
    state = _start_oauth(shop)
    shop.cookies.clear()
    assert _callback(shop, state) == 401
    login_admin_with_2fa(shop)
    assert _callback(shop, state) == 403
    assert _receiver(shop) == OWNER_ID


def _signed(secret: str, data_id: str) -> dict[str, str]:
    manifest = f"id:{data_id};request-id:req-1;ts:1766430000;"
    digest = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return {"X-Signature": f"ts=1766430000,v1={digest}", "X-Request-Id": "req-1"}


def test_forged_webhooks_are_rejected(shop: TestClient) -> None:
    url, body = f"{WEBHOOK}?data.id=9&type=payment", {"data": {"id": "9"}, "type": "payment"}
    # Sem segredo configurado nada e aceito, mesmo fora de producao
    assert shop.post(url, json=body).status_code == 401

    shop.app.state.settings.mercadopago_webhook_secret = SecretStr("segredo-certo")
    assert shop.post(url, json=body).status_code == 401
    assert shop.post(url, json=body, headers=_signed("segredo-errado", "9")).status_code == 401
    # Assinatura verdadeira de outro pagamento nao serve para este
    assert shop.post(url, json=body, headers=_signed("segredo-certo", "8")).status_code == 401
    ok = shop.post(
        f"{WEBHOOK}?data.id=9&type=merchant_order", headers=_signed("segredo-certo", "9")
    )
    assert ok.json()["status"] == "ignored"
