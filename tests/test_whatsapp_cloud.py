"""API oficial do WhatsApp ao lado do Wuzapi: painel, agentes e avisos, com uma Meta simulada."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from app.core.channels.manager_gate import resolve_verified_channel_manager
from app.database.base import utc_now
from app.database.models import (
    AppSetting,
    AuditLog,
    Conversation,
    HumanHandoff,
    Message,
    NotificationDispatchLog,
    NotificationRecipient,
    WuzapiConfig,
)
from app.services import whatsapp_cloud_service as cloud
from app.services.security import encrypt_secret
from app.services.staff_notifications import (
    dispatch_staff_notification,
    notify_customer,
    retry_pending_notifications,
)
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, login_admin_with_2fa, login_with_2fa
from tests.test_admin_orders import fresh_code
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/integrations/whatsapp-cloud"
HOOK = "/api/v1/webhooks/meta-whatsapp"
TOKEN = "EAATokenFalsoDeTeste1234567890"
APP_SECRET = "segredo-falso-do-app"
NUMBER, WABA = "100200300400", "900800700600"
CLIENT = "5511988887777"


class FakeMeta:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.wuzapi: list[dict] = []
        self.calls: list[httpx.Request] = []
        self.refuse: int | None = None
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.url.host != "graph.facebook.com":
            self.wuzapi.append(json.loads(request.content or "{}"))
            return httpx.Response(200, json={"success": True, "data": {"Id": "wz-1"}})
        path = request.url.path
        if path.endswith("/phone_numbers"):
            proof = hmac.new(APP_SECRET.encode(), TOKEN.encode(), hashlib.sha256).hexdigest()
            if request.url.params["appsecret_proof"] != proof:
                return httpx.Response(400, json={"error": {"code": 100, "message": TOKEN}})
            phone = {"id": NUMBER, "display_phone_number": "+55 11 3000-0000", "verified_name": "Loja"}
            return httpx.Response(200, json={"data": [phone]})
        if path.endswith("/subscribed_apps"):
            return httpx.Response(200, json={"success": True})
        body = json.loads(request.content)
        if self.refuse and body["type"] == "text":
            return httpx.Response(400, json={"error": {"code": self.refuse}})
        self.sent.append(body)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.{len(self.sent)}"}]})


@pytest.fixture
def meta(store: Store) -> FakeMeta:  # noqa: F811
    fake = FakeMeta()
    store.client.app.state.chat_service._use_configured_llm = False
    store.client.app.state.meta_whatsapp_transport = fake.transport
    store.client.app.state.wuzapi_http_transport = fake.transport
    return fake


def connect(store: Store, **changes: str) -> httpx.Response:  # noqa: F811
    body = {
        "token": TOKEN,
        "app_secret": APP_SECRET,
        "phone_number_id": NUMBER,
        "waba_id": WABA,
        "code": fresh_code(store),
        **changes,
    }
    return store.client.put(URL, json=body)


def notices(store: Store, **changes: str) -> httpx.Response:  # noqa: F811
    body = {"notices_channel": "meta", "template_name": "aviso_loja", "template_language": "pt_BR"}
    return store.client.put(f"{URL}/notices", json={**body, **changes})


def receive(store: Store, message: dict, *, number: str = NUMBER, secret: str = APP_SECRET):  # noqa: F811
    value = {"metadata": {"phone_number_id": number}, **message}
    raw = json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()
    signature = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return store.client.post(HOOK, content=raw, headers={"X-Hub-Signature-256": signature})


def text(body: str, message_id: str = "wamid.in1", **sender: str) -> dict:
    who = sender or {"from": CLIENT}
    return {"messages": [{"id": message_id, "type": "text", "text": {"body": body}, **who}]}


def pair_wuzapi(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        db.add(
            WuzapiConfig(
                base_url="http://127.0.0.1:8080",
                user_token_enc=encrypt_secret("tok", store.settings),
                connected=True,
                logged_in=True,
                phone_jid="5511900000000@s.whatsapp.net",
            )
        )
        db.commit()


def tell_customer(store: Store, meta: FakeMeta, **extra: object) -> dict:  # noqa: F811
    with store.db() as db:
        return notify_customer(
            db,
            store.settings,
            phone="11988887777",
            name="Ana",
            event_type="order_paid",
            reference_code="PED-1",
            message="Olá, Ana.\n\nPedido: PED-1\nVeja em https://loja.test/pedidos",
            wuzapi_transport=meta.transport,
            **extra,
        )


def test_only_admin_with_a_fresh_code_connects(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    client = store.client
    client.cookies.clear()
    assert client.get(URL).status_code == 401
    login_with_2fa(client, **CUSTOMER_LOGIN_PAYLOAD)
    assert client.get(URL).status_code == 403
    assert notices(store).status_code == 403
    client.cookies.clear()
    login_admin_with_2fa(client)
    assert connect(store, code="000000").status_code == 401
    assert not meta.calls


def test_credentials_are_checked_with_meta_and_never_returned(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    refused = connect(store, app_secret="outro-segredo-errado")
    assert refused.status_code == 422 and TOKEN not in refused.text
    assert connect(store, phone_number_id="999999999").status_code == 422
    assert store.client.get(URL).json()["configured"] is False

    saved = connect(store)
    assert saved.status_code == 200, saved.text
    data = saved.json()
    assert data["enabled"] and data["subscribed"] and data["display_phone"] == "+55 11 3000-0000"
    assert data["webhook_url"].endswith(HOOK)
    for response in (saved, store.client.get(URL)):
        assert TOKEN not in response.text and APP_SECRET not in response.text
    with store.db() as db:
        row = db.get(AppSetting, cloud.SETTING_KEY)
        assert TOKEN not in row.secret_enc and TOKEN not in json.dumps(row.value_json)
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "whatsapp_cloud.connected"))
        assert TOKEN not in json.dumps(audit.after_json)

    challenge = {"hub.mode": "subscribe", "hub.challenge": "42"}
    good = store.client.get(HOOK, params={**challenge, "hub.verify_token": data["verify_token"]})
    assert good.status_code == 200 and good.text == "42"
    assert store.client.get(HOOK, params={**challenge, "hub.verify_token": "x"}).status_code == 401


def test_agents_answer_on_the_channel_the_customer_used(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    pair_wuzapi(store)
    assert receive(store, text("Olá"), secret="falso").status_code == 401
    assert receive(store, text("Olá"), number="1").json()["status"] == "ignored"

    answer = receive(store, text("Qual o horário de funcionamento?")).json()
    assert answer["results"][0]["reply_sent_via_meta"] is True
    assert answer["results"][0]["assigned_agent"] == "operation_info"
    assert meta.sent[0]["to"] == CLIENT and meta.sent[0]["type"] == "text"
    assert not meta.wuzapi
    assert receive(store, text("Qual o horário de funcionamento?")).json()["duplicates_ignored"] == 1
    assert len(meta.sent) == 1


def test_customer_with_username_and_no_phone_is_served(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    user_id = "BR.5511988887777"
    receive(store, text("Olá", from_user_id=user_id))
    assert meta.sent[0]["recipient"] == user_id and "to" not in meta.sent[0]
    receive(store, text("Quero falar com um atendente humano", "wamid.in2", from_user_id=user_id))
    assert "telefone com DDD" in meta.sent[-1]["text"]["body"]
    with store.db() as db:
        assert db.scalar(select(HumanHandoff)) is not None
        assert db.scalar(select(Conversation).where(Conversation.session_id == cloud.meta_session_id(user_id)))
        # O ID nao serve para se passar pelo telefone de um gestor
        assert (
            resolve_verified_channel_manager(db, channel="whatsapp_meta", sender_phone_e164=None) is None
        )


def test_staff_is_warned_of_a_handoff_through_the_official_api(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    notices(store)
    with store.db() as db:
        # Sem ninguem cadastrado, o aviso fica registrado em vez de quebrar o chamado
        warn = {"department": "atendimento_humano", "event_type": "human_handoff", "message": "Chamado 1"}
        assert dispatch_staff_notification(**warn, db=db, settings=store.settings)["wuzapi_sent_count"] == 0
        db.add(
            NotificationRecipient(
                event_type="human_handoff", recipient_name="Bia", whatsapp_phone="5511977776666"
            )
        )
        db.commit()
        sent = dispatch_staff_notification(
            **warn, db=db, settings=store.settings, wuzapi_transport=meta.transport
        )
    assert sent["wuzapi_sent_count"] == 1 and sent["channel"] == "meta_whatsapp"
    assert meta.sent[-1]["to"] == "5511977776666"


def test_notice_is_free_text_inside_24h_and_template_outside(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    assert notices(store).status_code == 200
    assert tell_customer(store, meta)["status"] == "sent"
    template = meta.sent[-1]["template"]
    assert template["name"] == "aviso_loja"
    header, body = (p["text"] for p in template["components"][0]["parameters"])
    assert header and "\n" not in body
    assert body == "Olá, Ana. Pedido: PED-1. Veja em https://loja.test/pedidos"

    # A Meta pode informar o numero sem o nono digito
    receive(store, {"messages": [{"id": "w9", "from": "551188887777", "type": "text", "text": {"body": "Oi"}}]})
    assert tell_customer(store, meta)["status"] == "sent"
    assert meta.sent[-1]["type"] == "text"

    meta.refuse = 131047
    assert tell_customer(store, meta)["status"] == "sent"
    assert meta.sent[-1]["type"] == "template"

    meta.refuse = None
    with store.db() as db:
        db.execute(update(Message).values(created_at=utc_now() - timedelta(hours=25)))
        db.commit()
    tell_customer(store, meta)
    assert meta.sent[-1]["type"] == "template"


def test_without_template_the_notice_waits_with_a_clear_reason(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    notices(store, template_name="")
    result = tell_customer(store, meta)
    assert result["status"] == "pending_retry" and "24 h" in result["error"]
    notices(store)
    with store.db() as db:
        done = retry_pending_notifications(
            db, settings=store.settings, meta_transport=meta.transport, ignore_backoff=True
        )
        assert done["sent"] == 1
        log = db.scalar(select(NotificationDispatchLog))
        assert log.provider == "meta_whatsapp" and log.external_id == "wamid.1"
    # A Meta aceitou, mas depois avisou que nao entregou
    failure = {"id": "wamid.1", "status": "failed", "errors": [{"code": 131026, "title": "Undeliverable"}]}
    receive(store, {"statuses": [failure]})
    with store.db() as db:
        log = db.scalar(select(NotificationDispatchLog))
        assert log.status == "failed" and "131026" in log.error_message


def test_notices_use_the_chosen_channel_and_fall_back(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    connect(store)
    pair_wuzapi(store)
    notices(store, notices_channel="wuzapi")
    tell_customer(store, meta)
    assert len(meta.wuzapi) == 1 and not meta.sent
    notices(store)
    tell_customer(store, meta)
    assert len(meta.wuzapi) == 1 and len(meta.sent) == 1
    # Propaganda nunca sai pela API oficial
    tell_customer(store, meta, marketing=True)
    assert len(meta.wuzapi) == 2 and len(meta.sent) == 1
    # QR Code fora do ar: o aviso sai pela oficial
    notices(store, notices_channel="wuzapi")
    with store.db() as db:
        db.execute(update(WuzapiConfig).values(connected=False, logged_in=False))
        db.commit()
    tell_customer(store, meta)
    assert len(meta.wuzapi) == 2 and len(meta.sent) == 2


def test_turning_off_stops_answers_and_turning_on_needs_a_code(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    assert store.client.post(f"{URL}/enabled", json={"enabled": False}).status_code == 200
    connect(store)
    assert store.client.post(f"{URL}/enabled", json={"enabled": False}).json()["enabled"] is False
    off = receive(store, text("Olá"))
    assert off.status_code == 200 and off.json()["reason"] == "channel_disabled"
    assert store.client.post(f"{URL}/test", json={"phone": CLIENT}).status_code == 422
    assert store.client.post(f"{URL}/enabled", json={"enabled": True}).status_code == 401
    on = store.client.post(f"{URL}/enabled", json={"enabled": True, "code": fresh_code(store)})
    assert on.json()["enabled"] is True
    notices(store)
    assert store.client.post(f"{URL}/test", json={"phone": CLIENT}).json() == {"sent": True}
    assert notices(store, template_name="Aviso Loja").status_code == 422
