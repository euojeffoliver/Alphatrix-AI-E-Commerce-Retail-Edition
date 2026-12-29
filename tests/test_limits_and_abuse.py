"""Prazo de retirada, cupom por pessoa, pedido vencido e numeros absurdos."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.database.base import utc_now
from app.database.models import AuditLog, Coupon, Order, User
from app.services.mercadopago_service import expire_unpaid_online_orders
from app.services.store_maintenance import cancel_unclaimed_pickups
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import login_admin_with_2fa, register_customer_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import CUSTOMER, WhatsApp, whatsapp  # noqa: F401

PICKUP = {"fulfillment_mode": "store_pickup", "payment_method": "pickup_pix"}


def _reserve(shop: Store, **extra: object) -> str:
    shop.add(2)
    response = shop.checkout(**PICKUP, **extra)
    assert response.status_code == 201, response.text
    return response.json()["order_number"]


def _set(shop: Store, number: str, **values: object) -> None:
    with shop.db() as db:
        db.execute(update(Order).where(Order.order_number == number).values(**values))
        db.commit()


def _sweep(shop: Store, whatsapp: WhatsApp) -> list[str]:  # noqa: F811
    with shop.db() as db:
        return cancel_unclaimed_pickups(db, shop.settings, wuzapi_transport=whatsapp.transport)


# --- Prazo de quem paga na retirada ---


def test_unclaimed_pickup_returns_stock_and_warns_once(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    today = now_brasilia().date()
    number = _reserve(store)
    assert store.stock() == 3
    assert f"até {today + timedelta(days=3):%d/%m/%Y}" in store.client.get("/pedidos").text

    _set(store, number, pickup_deadline=today)
    assert _sweep(store, whatsapp) == []  # o ultimo dia ainda vale
    _set(store, number, pickup_deadline=today - timedelta(days=1))
    assert _sweep(store, whatsapp) == [number]
    assert _sweep(store, whatsapp) == []
    assert store.stock() == 5
    confirmed, message = whatsapp.to(CUSTOMER)
    assert "Pedido: Confirmado" in confirmed
    assert "Pedido: Cancelado" in message and "O prazo para retirar terminou" in message
    with store.db() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.actor_channel == "pickup_deadline")).entity_id == number


@pytest.mark.parametrize(
    "values",
    [
        {"status": "delivered"},
        {"payment_status": "paid"},
        {"pickup_deadline": None},  # pedido de antes do prazo existir
    ],
)
def test_deadline_ignores_orders_already_settled(
    store: Store, whatsapp: WhatsApp, values: dict[str, object]  # noqa: F811
) -> None:
    number = _reserve(store)
    _set(store, number, **{"pickup_deadline": now_brasilia().date() - timedelta(days=9), **values})
    assert _sweep(store, whatsapp) == []
    assert store.stock() == 3


def test_ready_notice_restarts_the_deadline(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    number = _reserve(store)
    today = now_brasilia().date()
    _set(store, number, pickup_deadline=today)
    login_admin_with_2fa(store.client)
    saved = store.client.put("/api/v1/admin/store/pickup-deadline", json={"days": 5})
    assert saved.json() == {"days": 5, "max_open": 2}
    assert store.client.put("/api/v1/admin/store/pickup-deadline", json={"days": 0}).status_code == 422
    store.client.patch(f"/api/v1/admin/orders/{number}/status", json={"status": "ready_for_pickup"})
    assert f"Retirar até: {today + timedelta(days=5):%d/%m/%Y}" in whatsapp.to(CUSTOMER)[-1]


# --- Cupom de uso limitado por pessoa ---


def test_coupon_needs_a_confirmed_whatsapp_and_remembers_it(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        db.add(Coupon(code="UMA", kind="percent", value=Decimal("10"), max_uses_per_customer=1))
        db.commit()

    def shopper(email: str, phone: str, *, confirmed: bool) -> TestClient:
        client = TestClient(store.client.app)
        register_customer_with_2fa(
            client, {"email": email, "password": "Trilho!Verde82x", "full_name": "Pessoa Nova", "phone": phone}
        )
        with store.db() as db:
            user = db.scalar(select(User).where(User.email == email))
            user.phone_verified_at = utc_now() if confirmed else None
            db.commit()
        client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
        return client

    def buy(client: TestClient):  # type: ignore[no-untyped-def]
        return client.post(
            "/api/v1/checkout",
            json={**PICKUP, "customer_name": "Pessoa Nova", "customer_phone": "11999998888", "coupon_code": "uma"},
        )

    invented = buy(shopper("a@teste.com", "11911112222", confirmed=False))
    assert invented.status_code == 422
    assert invented.json()["error"]["details"] == {"confirm_phone": True}
    assert buy(shopper("b@teste.com", "11911112222", confirmed=True)).status_code == 201

    # Trocou o numero da conta para liberar o antigo em outra: continua sendo a mesma pessoa
    with store.db() as db:
        db.execute(update(User).where(User.email == "b@teste.com").values(phone="5511933334444"))
        db.commit()
    again = buy(shopper("c@teste.com", "11911112222", confirmed=True))
    assert again.json()["error"]["message"] == "Você já usou este cupom."


# --- Pedido vencido com a pagina aberta ---


def test_expired_order_is_replaced_when_the_page_stays_open(store: Store) -> None:  # noqa: F811
    store.add(2)
    same_page = {"Idempotency-Key": "pagina-aberta"}
    body = {
        "fulfillment_mode": "store_pickup",
        "customer_name": "Cliente Teste",
        "customer_phone": "11999998888",
        "payment_method": "mercadopago_checkout",
    }
    first = store.client.post("/api/v1/checkout", headers=same_page, json=body).json()
    with store.db() as db:
        db.execute(update(Order).values(created_at=utc_now() - timedelta(days=2)))
        db.commit()
        assert expire_unpaid_online_orders(db, store.settings) == [first["order_number"]]
    second = store.client.post("/api/v1/checkout", headers=same_page, json=body).json()
    assert second["order_number"] != first["order_number"]
    assert (second["status"], store.stock()) == ("pending", 3)
    third = store.client.post("/api/v1/checkout", headers=same_page, json=body).json()
    assert third["order_number"] == second["order_number"]


# --- Numeros absurdos e dois cliques no painel ---


def test_huge_ids_are_refused_in_portuguese(store: Store) -> None:  # noqa: F811
    huge = 10**30
    for response in (
        store.client.post("/api/v1/cart/items", json={"product_id": huge, "quantity": 1}),
        store.client.patch(f"/api/v1/cart/items/{huge}", json={"quantity": 1}),
    ):
        assert response.status_code == 422, response.text
        assert response.json()["error"]["message"] == "Número grande demais. Confira o que foi digitado."


def test_product_limits_and_double_save(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    url = "/api/v1/admin/website/products"
    product = {"name": "Produto Duplo", "category_id": 1, "price": "10", "description": "Teste"}
    for index, wrong in enumerate(
        ({"price": "1000000"}, {"price": "10.999"}, {"price": "-1"}, {"quantity_available": 1_000_001}, {"quantity_available": 10**20})
    ):
        assert store.client.post(url, json={**product, "sku": f"ERR-{index}", **wrong}).status_code == 422
    assert store.client.put(f"{url}/1", json={"price": "1000000"}).status_code == 422
    assert store.client.put(f"{url}/1", json={"quantity_available": 10**20}).status_code == 422

    barrier = Barrier(3)

    def save(_: int) -> tuple[int, str]:
        client = TestClient(store.client.app)
        client.cookies.update(store.client.cookies)
        barrier.wait()
        response = client.post(url, json={**product, "sku": "DUP-1"})
        return response.status_code, response.json().get("error", {}).get("message", "")

    with ThreadPoolExecutor(3) as pool:
        results = sorted(pool.map(save, range(3)))
    assert results == [(201, "")] + [(422, "Já existe um produto cadastrado com SKU 'DUP-1'.")] * 2


def test_store_refusals_are_in_portuguese(store: Store) -> None:  # noqa: F811
    def message(response) -> str:  # type: ignore[no-untyped-def]
        return response.json()["error"]["message"]

    add = lambda **body: message(store.client.post("/api/v1/cart/items", json=body))  # noqa: E731
    assert add(product_id=1, quantity=9) == "Só temos 5 un. de Cafeteira Italiana 3 Xícaras em estoque."
    assert add(product_id=99999, quantity=1) == "Produto não encontrado."
    assert "O valor máximo permitido é 99." in add(product_id=1, quantity=100)
    assert "Informe um número inteiro." in add(product_id=1, quantity="abc")
    assert "carrinho está vazio" in message(store.checkout(**PICKUP))
    taken = {"email": "customer-test@alphatrix.local", "password": "Trilho!Verde82x", "full_name": "Outra Pessoa", "phone": "11988887777"}
    assert message(TestClient(store.client.app).post("/api/v1/auth/register", json=taken)).startswith("Já existe uma conta")
