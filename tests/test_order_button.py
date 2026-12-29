"""Botao "Acompanhar pedido" na mensagem ao cliente, pelo QR Code e pela API oficial."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select, update

from app.database.models import NotificationDispatchLog, WuzapiConfig
from app.services.staff_notifications import TRACK_LINE, notify_customer, split_link_button
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_customer_messages import _use_domain
from tests.test_post_purchase import CUSTOMER, WhatsApp, _paid_order, whatsapp  # noqa: F401
from tests.test_whatsapp_cloud import CLIENT, FakeMeta, connect, meta, notices, receive, text  # noqa: F401

LINK = "https://loja.example.com/pedidos/AX-1"


def _told(store: Store) -> NotificationDispatchLog:  # noqa: F811
    with store.db() as db:
        [row] = db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.event_type == "order_paid"))
        return row


def test_paid_order_has_a_button_and_the_history_keeps_the_link(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    whatsapp.buttons = []
    _use_domain(store, "loja.example.com")
    number = _paid_order(store, whatsapp)
    link = f"https://loja.example.com/pedidos/{number}"

    [sent] = whatsapp.buttons
    assert sent["Phone"] == CUSTOMER and not whatsapp.to(CUSTOMER)
    assert sent["Buttons"] == [{"type": "cta_url", "title": "Acompanhar pedido", "url": link}]
    assert sent["Body"].endswith("\n\nAção: Toque no botão para acompanhar seu pedido.") and "http" not in sent["Body"]
    row = _told(store)
    assert row.status == "sent" and row.external_id and row.message.endswith(f"{TRACK_LINE}{link}")


def test_refused_button_becomes_one_text_with_the_link(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    _use_domain(store, "loja.example.com")
    number = _paid_order(store, whatsapp)
    [message] = whatsapp.to(CUSTOMER)
    assert message.endswith(f"/pedidos/{number}") and _told(store).status == "sent"


def test_button_in_doubt_is_not_followed_by_a_text(
    store: Store, whatsapp: WhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    whatsapp.connect()
    _use_domain(store, "loja.example.com")
    normal = whatsapp.api

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/send/buttons":
            raise httpx.ReadTimeout("demorou", request=request)
        return normal(request)

    monkeypatch.setattr(whatsapp.transport, "handler", slow)
    _paid_order(store, whatsapp)
    assert not whatsapp.to(CUSTOMER) and _told(store).status == "failed"


# O proprio numero da loja, com e sem o 9
@pytest.mark.parametrize("own", [CUSTOMER, CUSTOMER[:4] + CUSTOMER[5:]])
def test_store_talking_to_itself_gets_text(store: Store, whatsapp: WhatsApp, own: str) -> None:  # noqa: F811
    whatsapp.connect()
    whatsapp.buttons = []
    with store.db() as db:
        db.execute(update(WuzapiConfig).values(phone_jid=f"{own}:3@s.whatsapp.net"))
        db.commit()
    _use_domain(store, "loja.example.com")
    _paid_order(store, whatsapp)
    assert not whatsapp.buttons and sum(TRACK_LINE in message for message in whatsapp.to(CUSTOMER)) == 1


@pytest.mark.parametrize(
    "message",
    [
        f"{TRACK_LINE}http://127.0.0.1:8000/pedidos/AX-1",  # endereco local nao abre no celular
        f"Observações: {TRACK_LINE}{LINK}\n\nAção: Aguarde.",  # escrito pelo cliente, no meio
        "Ação: Em caso de dúvida, responda esta mensagem.",
        f"{'x' * 1024}{TRACK_LINE}{LINK}",  # passa do limite do botao
    ],
)
def test_messages_that_stay_as_text(message: str) -> None:
    assert split_link_button(message) is None


def test_official_api_uses_the_button_only_inside_24h(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    assert connect(store).status_code == 200 and notices(store).status_code == 200

    def tell() -> dict:
        with store.db() as db:
            told = notify_customer(
                db, store.settings, phone=CLIENT, name="Ana", event_type="order_paid", reference_code="AX-1",
                message=f"Pedido: Confirmado\n\nAção: {TRACK_LINE}{LINK}", wuzapi_transport=meta.transport,
            )
        assert told["status"] == "sent"
        return meta.sent[-1]

    outside = tell()
    assert outside["type"] == "template" and LINK in str(outside)
    receive(store, text("oi"))
    inside = tell()["interactive"]
    assert inside["type"] == "cta_url" and LINK not in inside["body"]["text"]
    assert inside["action"] == {"name": "cta_url", "parameters": {"display_text": "Acompanhar pedido", "url": LINK}}
