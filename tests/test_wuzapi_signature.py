"""O Wuzapi nao manda senha: ele assina cada aviso com a chave que a loja cadastra."""

from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import urlencode

from fastapi.testclient import TestClient
import httpx
import pytest

from app.core.channels.base import IncomingChannelMessage
from app.routes import webhooks
from app.services.wuzapi_service import connect_and_fetch_qr, keep_signing_key, save_wuzapi_config

HOOK = "/api/v1/webhooks/wuzapi"


class FakeWuzapi:
    """Guarda a chave e assina como o `callHookWithHmac` do Wuzapi: HMAC-SHA256 do formulario inteiro."""

    def __init__(self) -> None:
        self.key = ""
        self.calls: list[str] = []
        self.up = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        if not self.up:
            return httpx.Response(500, json={"error": "fora do ar"})
        if request.url.path == "/session/hmac/config":
            key = json.loads(request.content)["hmac_key"]
            if len(key) < 32:
                return httpx.Response(400, json={"error": "HMAC key must be at least 32 characters long"})
            self.key = key
        return httpx.Response(200, json={"data": {"connected": True, "loggedIn": True, "jid": "5511900000000@s.whatsapp.net"}})

    def send(self, client: TestClient, event: dict, *, key: str | None = None, change: bytes = b"") -> httpx.Response:
        body = urlencode({"instanceName": "loja", "jsonData": json.dumps(event), "userID": "1"}).encode()
        signature = hmac.new((key or self.key).encode(), body, hashlib.sha256).hexdigest()
        return client.post(HOOK, content=body + change, headers={
            "content-type": "application/x-www-form-urlencoded", "x-hmac-signature": signature,
        })


@pytest.fixture
def wuzapi(client: TestClient) -> FakeWuzapi:
    fake = FakeWuzapi()
    state = client.app.state
    with state.db_manager.session_factory() as db:
        save_wuzapi_config(db, state.settings, base_url="http://wuzapi.local:8080", user_token="tok", webhook_secret="curto")
        connect_and_fetch_qr(
            db, state.settings, webhook_base_url="http://loja.local", transport=httpx.MockTransport(fake)
        )
    return fake


def test_connecting_registers_the_key_before_the_session_starts(wuzapi: FakeWuzapi) -> None:
    assert wuzapi.calls.index("/session/hmac/config") < wuzapi.calls.index("/session/connect")
    assert len(wuzapi.key) == 64 and "curto" not in wuzapi.key


def test_signed_message_reaches_the_store(client: TestClient, wuzapi: FakeWuzapi, monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[IncomingChannelMessage] = []
    monkeypatch.setattr(webhooks, "_accept", lambda _db, messages, _raw: received.extend(messages) or [])
    monkeypatch.setattr(webhooks, "ai_replies_enabled", lambda _db: True)
    # Hoje o WhatsApp manda o codigo interno em Chat e o telefone em SenderAlt
    event = {"type": "Message", "event": {
        "Info": {"ID": "M1", "Chat": "777@lid", "Sender": "777@lid", "SenderAlt": "5511966664444@s.whatsapp.net", "IsFromMe": False},
        "Message": {"conversation": "Tem creatina? <&> ção"},
    }}
    assert wuzapi.send(client, event).status_code == 200
    assert [(item.text, item.sender_phone_e164) for item in received] == [("Tem creatina? <&> ção", "+5511966664444")]


def test_wrong_or_changed_signature_is_refused(client: TestClient, wuzapi: FakeWuzapi) -> None:
    event = {"type": "LoggedOut", "event": {}}
    assert wuzapi.send(client, event, key="x" * 64).status_code == 401
    assert wuzapi.send(client, event, change=b"&a=1").status_code == 401
    # Assinatura errada nao e salva por um segredo certo ao lado
    refused = client.post(HOOK, json=event, headers={"x-hmac-signature": "é".encode(), "X-Wuzapi-Webhook-Secret": "curto"})
    assert refused.status_code == 401


def test_key_is_registered_again_and_a_failure_is_not_fatal(client: TestClient, wuzapi: FakeWuzapi) -> None:
    state, transport = client.app.state, httpx.MockTransport(wuzapi)
    wuzapi.key = ""
    with state.db_manager.session_factory() as db:
        assert keep_signing_key(db, state.settings, transport=transport) is True
        assert wuzapi.send(client, {"type": "Connected", "event": {}}).status_code == 200
        wuzapi.up = False
        assert keep_signing_key(db, state.settings, transport=transport) is False
