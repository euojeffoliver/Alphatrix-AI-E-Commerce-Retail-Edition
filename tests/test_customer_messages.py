"""Mensagens do pedido ao cliente, o link de acompanhamento e o dominio usado nele."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from app.database.models import AuditLog
from app.exceptions import DomainValidationError
from app.services import order_messages
from app.services.public_address_service import (
    describe_public_address,
    normalize_public_address,
    public_base_url,
    save_public_address,
)
from tests.seed_fixtures import login_admin_with_2fa, unlock_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import CUSTOMER, WhatsApp, _paid_order, _set_status, whatsapp  # noqa: F401

IDENTITY = "/api/v1/admin/website/branding/identity"
NOTICES = "/api/v1/admin/store/order-notices"


def _use_domain(store: Store, value: str) -> None:  # noqa: F811
    with store.db() as db:
        save_public_address(db, store.settings, raw=value, actor=None)
        db.commit()


def test_paid_delivery_message_has_the_exact_layout(
    store: Store, whatsapp: WhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(order_messages, "_delivery_days", lambda _store: 3)
    monkeypatch.setattr(order_messages, "add_business_days", lambda *_args: date(2026, 12, 30))
    whatsapp.connect()
    _use_domain(store, "loja.example.com")
    number = _paid_order(store, whatsapp)

    [message] = whatsapp.to(CUSTOMER)
    header, received, *lines = message.split("\n")
    assert header and received == "Recebemos seu pedido e já vamos preparar."
    # Depois da confirmacao, so uma linha em branco entre os blocos
    assert lines[1] == "Pedido: Confirmado, entrega"
    assert [i for i, line in enumerate(lines) if not line] == [0, 2, 5, len(lines) - 2]
    assert lines[3].startswith("Cliente: ")
    assert lines[4] == f"Código do Pedido: {number}"
    assert lines[6] == "Pagamento: Aprovado"
    assert "Prazo: até 30/12/2026" in lines
    assert lines[-1] == f"Ação: Acompanhe seu pedido: https://loja.example.com/pedidos/{number}"
    # Sem repetir: cada informacao aparece uma vez, e o telefone dele nao interessa a ele
    labels = [line.split(":")[0] for line in lines[1:] if line and not line.startswith("- ")]
    assert len(labels) == len(set(labels))
    assert "Telefone" not in labels and "Observações" not in labels


def test_order_link_asks_for_login_and_opens_the_right_order(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    number = _paid_order(store, whatsapp)
    opened = store.client.get(f"/pedidos/{number}", follow_redirects=False)
    assert opened.headers["location"] == f"/pedidos#{number}"
    assert f'id="{number}"' in store.client.get("/pedidos").text

    store.client.post("/api/v1/auth/logout")
    asked = store.client.get(f"/pedidos/{number}", follow_redirects=False)
    assert asked.headers["location"] == f"/login?next=/pedidos/{number}"
    assert f"/pedidos/{number}" in store.client.get(asked.headers["location"]).text
    hostile = store.client.get("/pedidos/%0d%0aSet-Cookie:x", follow_redirects=False)
    assert "set-cookie" not in hostile.headers and "\n" not in hostile.headers["location"]


def test_optional_messages_stay_quiet_until_the_store_turns_them_on(
    store: Store, whatsapp: WhatsApp  # noqa: F811
) -> None:
    whatsapp.connect()
    first = _paid_order(store, whatsapp)
    whatsapp.sent.clear()
    assert store.client.put(NOTICES, json={"shipped": True, "delivered": True}).status_code == 403

    assert _set_status(store, first, "shipped").json()["notify_detail"] == "disabled"
    assert whatsapp.sent == []
    assert store.client.get(NOTICES).json() == {"shipped": False, "delivered": False}
    assert store.client.put(NOTICES, json={"shipped": True, "delivered": True}).status_code == 200
    delivered = store.client.patch(f"/api/v1/admin/orders/{first}/status", json={"status": "delivered"})
    assert delivered.json()["customer_notified"] is True
    assert "Pedido: Entregue" in whatsapp.to(CUSTOMER)[0]


def test_ready_for_pickup_is_always_sent(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    number = _paid_order(store, whatsapp, fulfillment_mode="store_pickup", shipping_address=None)
    whatsapp.sent.clear()
    assert _set_status(store, number, "ready_for_pickup").json()["customer_notified"] is True
    [message] = whatsapp.to(CUSTOMER)
    assert "Pedido: Pronto para retirada" in message and "Retirar em: " in message
    assert "Entregar em" not in message


@pytest.mark.parametrize(
    ("typed", "saved"),
    [
        ("", ""),
        (" Loja.com.br/ ", "https://loja.com.br"),
        ("http://loja.com.br", "https://loja.com.br"),
        ("https://abc-1.tunel.dev", "https://abc-1.tunel.dev"),
        ("127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("localhost:8000", "http://localhost:8000"),
        ("192.168.0.10:8000", "http://192.168.0.10:8000"),
    ],
)
def test_domain_accepts_what_a_person_would_type(typed: str, saved: str) -> None:
    assert normalize_public_address(typed, allow_local=True) == saved


@pytest.mark.parametrize(
    "typed",
    [
        "loja", "loja.com.br/pedidos", "loja.com.br?x=1", "loja.com.br#x", "javascript:alert(1)",
        "ftp://loja.com.br", "loja.com.br@golpe.com", "loja .com.br", "loja.com.br\nx", "8.8.8.8",
        "loja.com.br:porta", "https://", "[::1", "-loja.com.br",
    ],
)
def test_domain_refuses_anything_else(typed: str) -> None:
    with pytest.raises(DomainValidationError):
        normalize_public_address(typed, allow_local=True)


def test_local_address_is_refused_in_production() -> None:
    with pytest.raises(DomainValidationError):
        normalize_public_address("127.0.0.1:8000", allow_local=False)


def test_domain_only_changes_with_the_website_2fa(store: Store) -> None:  # noqa: F811
    client = store.client
    payload: dict[str, Any] = {"store_name": "Loja Teste", "tagline": "Tudo certo", "public_address": "golpe.com"}
    assert client.put(IDENTITY, json=payload).status_code == 403
    assert login_admin_with_2fa(client, open_settings=False).status_code == 200
    assert client.put(IDENTITY, json=payload).status_code == 403
    with store.db() as db:
        assert public_base_url(db, store.settings) is None

    unlock_with_2fa(client, "/api/v1/admin/website/branding/unlock-2fa")
    saved = client.put(IDENTITY, json={**payload, "public_address": "Loja.com.br/"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["public_address"] == {"url": "https://loja.com.br", "locked": False}
    refused = client.put(IDENTITY, json={**payload, "store_name": "Outra", "public_address": "loja"})
    assert refused.status_code >= 400
    state = client.get("/api/v1/admin/website/branding").json()
    assert (state["store_name"], state["public_address"]["url"]) == ("Loja Teste", "https://loja.com.br")
    with store.db() as db:
        [entry] = db.query(AuditLog).filter_by(action="store.public_address_updated")
        assert entry.after_json == {"url": "https://loja.com.br"}


def test_production_uses_the_domain_of_the_installation(store: Store) -> None:  # noqa: F811
    _use_domain(store, "antigo.example.com")
    production = store.settings.model_copy(update={"app_env": "production", "app_domain": "loja.example.com"})
    with store.db() as db:
        assert describe_public_address(db, production) == {"url": "https://loja.example.com", "locked": True}
        save_public_address(db, production, raw="outro.example.com", actor=None)
        db.commit()
        assert public_base_url(db, store.settings) == "https://antigo.example.com"
