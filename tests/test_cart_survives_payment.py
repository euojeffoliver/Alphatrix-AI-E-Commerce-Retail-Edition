"""O carrinho so perde os itens quando o pagamento e aprovado, sem duplicar pedido nem estoque."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.database.base import utc_now
from app.database.models import Cart, Inventory, MercadoPagoConnection, Order, PaymentTransaction
from app.services import mercadopago_service as mp
from app.services.analytics_service import build_admin_analytics
from app.services.security import encrypt_secret
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, TEST_CUSTOMER_EMAIL, login_with_2fa

ADDRESS = "Rua das Flores, 100 - Centro"


class Store:
    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.settings = client.app.state.settings
        self.payments: dict[str, dict] = {}
        self.preferences: list[dict] = []
        self.closed: list[str] = []
        self.search_down = False
        client.app.state.mercadopago_http_transport = httpx.MockTransport(self.api)

    def db(self):
        return self.client.app.state.db_manager.session_factory()

    def api(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "PUT":
            self.closed.append(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={})
        if path == "/checkout/preferences":
            body = json.loads(request.content)
            self.preferences.append(body)
            ref = body["external_reference"]
            return httpx.Response(
                201, json={"id": f"pref-{ref}", "init_point": f"https://mercadopago.test/{ref}"}
            )
        if path == "/v1/payments/search":
            if self.search_down:
                return httpx.Response(500, json={})
            ref = request.url.params["external_reference"]
            found = [p for p in self.payments.values() if p["external_reference"] == ref]
            return httpx.Response(200, json={"results": found})
        payment = self.payments.get(path.rsplit("/", 1)[-1])
        return httpx.Response(200, json=payment) if payment else httpx.Response(404, json={})

    def add(self, quantity: int, product_id: int = 1) -> None:
        response = self.client.post(
            "/api/v1/cart/items", json={"product_id": product_id, "quantity": quantity}
        )
        assert response.status_code in (200, 201), response.text

    def cart(self) -> dict[int, int]:
        items = self.client.get("/api/v1/cart").json()["items"]
        return {item["product_id"]: item["quantity"] for item in items}

    def checkout(self, **overrides: object) -> httpx.Response:
        return self.client.post(
            "/api/v1/checkout",
            headers={"Idempotency-Key": f"chk-{uuid4()}"},
            json={
                "fulfillment_mode": "delivery",
                "customer_name": "Cliente Teste",
                "customer_phone": "11999998888",
                "shipping_address": ADDRESS,
                "payment_method": "mercadopago_checkout",
                **overrides,
            },
        )

    def pay(self, order: dict, payment_id: str, status: str = "approved", detail: str = "") -> None:
        self.payments[payment_id] = {
            "id": payment_id,
            "status": status,
            "status_detail": detail,
            "external_reference": order["order_number"],
            "transaction_amount": float(order["total_amount"]),
            "currency_id": "BRL",
            "collector_id": 501,
            "live_mode": True,
        }

    def notify(self, payment_id: str) -> None:
        with self.db() as db:
            mp.reconcile_mercadopago_payment(
                db,
                self.settings,
                data_id=payment_id,
                event_id=f"evt-{uuid4()}",
                mp_transport=httpx.MockTransport(self.api),
            )

    def stock(self, product_id: int = 1) -> int:
        with self.db() as db:
            return db.scalar(
                select(Inventory.quantity_available).where(Inventory.product_id == product_id)
            )

    def orders(self) -> dict[str, tuple[str, str]]:
        with self.db() as db:
            return {o.order_number: (o.status, o.payment_status) for o in db.scalars(select(Order))}


@pytest.fixture()
def store(seeded_client: TestClient) -> Iterator[Store]:
    store = Store(seeded_client)
    with store.db() as db:
        db.add(
            MercadoPagoConnection(
                connection_mode="production_token",
                mp_user_id="501",
                sandbox_enabled=False,
                access_token_enc=encrypt_secret("APP_USR-501", store.settings),
            )
        )
        for inventory in db.scalars(select(Inventory)):
            inventory.quantity_available = 5
            inventory.quantity_reserved = 0
        db.commit()
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    yield store


def test_giving_up_keeps_the_cart_and_paying_empties_it(store: Store) -> None:
    store.add(2)
    order = store.checkout().json()
    assert store.cart() == {1: 2}

    page = store.client.get(
        "/checkout/mercadopago/retorno",
        params={"order_number": order["order_number"], "result": "failure", "payment_id": "null"},
    )
    assert "Voltar ao carrinho" in page.text
    assert store.cart() == {1: 2}

    store.pay(order, "9", "rejected")
    store.notify("9")
    assert store.cart() == {1: 2}

    store.pay(order, "10")
    store.notify("10")
    store.notify("10")
    assert store.cart() == {}
    assert store.stock() == 3


def test_paying_again_reuses_the_same_order(store: Store) -> None:
    store.add(2)
    first = store.checkout().json()
    second = store.checkout(customer_phone="11988887777").json()
    assert second["order_number"] == first["order_number"]
    assert second["checkout_url"] == first["checkout_url"]
    assert len(store.preferences) == 1
    assert store.stock() == 3


def test_changed_cart_replaces_the_order_and_returns_stock(store: Store) -> None:
    store.add(2)
    first = store.checkout().json()
    # As 5 unidades seguem disponiveis para ele, inclusive as 2 que o proprio pedido separou
    store.add(3)
    second = store.checkout().json()
    assert store.orders() == {
        first["order_number"]: ("cancelled", "failed"),
        second["order_number"]: ("pending", "pending"),
    }
    assert store.closed == [f"pref-{first['order_number']}"]
    assert store.stock() == 0
    refused = store.client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    assert refused.status_code == 422


def test_items_added_after_checkout_stay_in_the_cart(store: Store) -> None:
    store.add(2)
    order = store.checkout().json()
    store.add(1)
    store.add(1, product_id=2)
    store.pay(order, "10")
    store.notify("10")
    assert store.cart() == {1: 1, 2: 1}


def test_order_already_paid_is_not_charged_twice(store: Store) -> None:
    """Sem webhook (localhost), o novo checkout descobre o pagamento antes de cobrar de novo."""
    store.add(2)
    order = store.checkout().json()
    store.pay(order, "10")
    again = store.checkout()
    assert again.status_code == 422
    assert "já foi pago" in again.text
    assert store.orders() == {order["order_number"]: ("confirmed", "paid")}
    assert store.cart() == {}


@pytest.mark.parametrize("detail", ["pending_waiting_payment", "pending_waiting_transfer"])
def test_boleto_or_pix_in_progress_is_not_cancelled_by_a_new_checkout(
    store: Store, detail: str
) -> None:
    store.add(1)
    waiting = store.checkout().json()
    store.pay(waiting, "10", "pending", detail)
    store.notify("10")
    store.add(1)
    store.checkout()
    assert store.orders()[waiting["order_number"]] == ("pending", "pending")
    assert store.stock() == 2


def test_expired_order_keeps_the_cart(store: Store) -> None:
    store.add(5)
    order = store.checkout().json()
    with store.db() as db:
        db.scalar(select(Order)).created_at = utc_now() - timedelta(hours=2)
        db.commit()
        mp.expire_unpaid_online_orders(db, store.settings)
    assert store.cart() == {1: 5}
    new = store.checkout().json()
    assert new["order_number"] != order["order_number"]
    assert store.stock() == 0


def test_choosing_pickup_after_giving_up_uses_the_stock_once(store: Store) -> None:
    store.add(5)
    store.checkout()
    store.search_down = True  # falha do Mercado Pago nao impede a compra
    pickup = store.checkout(
        fulfillment_mode="store_pickup", payment_method="pickup_pix", shipping_address=None
    )
    assert pickup.status_code in (200, 201), pickup.text
    assert store.stock() == 0
    assert store.cart() == {}


def test_link_of_another_seller_is_not_reused(store: Store) -> None:
    store.add(1)
    first = store.checkout().json()
    with store.db() as db:
        db.scalar(select(MercadoPagoConnection)).mp_user_id = "777"
        db.commit()
    assert store.checkout().json()["order_number"] != first["order_number"]


def test_sandbox_checkout_does_not_send_the_real_customer_email(store: Store) -> None:
    store.add(1)
    store.checkout()
    assert store.preferences[-1]["payer"]["email"] == TEST_CUSTOMER_EMAIL
    with store.db() as db:
        db.scalar(select(MercadoPagoConnection)).sandbox_enabled = True
        db.commit()
    store.checkout(payment_method="mercadopago_sandbox")
    assert "payer" not in store.preferences[-1]
    assert "Comprador" in store.client.get("/checkout").text


def test_dashboard_only_counts_paid_orders(store: Store) -> None:
    store.add(2)
    order = store.checkout().json()

    def metrics() -> dict:
        with store.db() as db:
            return build_admin_analytics(db, period="7d")

    def total(data: dict) -> float:
        return sum(point["revenue"] for point in data["series"])

    before = metrics()
    assert total(before) == 0
    assert before["top_products"] == []
    assert "Aguardando pagamento" in json.dumps(before, ensure_ascii=False)
    assert "Aguardando pagamento" in store.client.get("/pedidos").text

    store.pay(order, "10")
    store.notify("10")
    after = metrics()
    assert total(after) == float(order["total_amount"])
    assert after["top_products"][0]["units_sold"] == 2
    with store.db() as db:
        assert db.scalar(select(func.count(Cart.id)).where(Cart.status == "active")) >= 1
        assert db.scalar(select(PaymentTransaction.status)) == "approved"
