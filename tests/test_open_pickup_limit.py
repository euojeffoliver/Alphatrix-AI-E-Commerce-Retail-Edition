"""Ninguem prende o estoque com varios pedidos para pagar na retirada."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database.base import utc_now
from app.database.models import Order, User
from app.services import order_service
from tests.seed_fixtures import login_admin_with_2fa, register_customer_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

PICKUP = {"fulfillment_mode": "store_pickup", "payment_method": "pickup_pix"}
LIMIT_URL = "/api/v1/admin/store/pickup-deadline"


def _pickup(shop: Store, product_id: int = 1) -> httpx.Response:
    shop.add(1, product_id)
    return shop.checkout(**PICKUP)


def _set_status(shop: Store, number: str, status: str) -> None:
    with shop.db() as db:
        db.execute(update(Order).where(Order.order_number == number).values(status=status))
        db.commit()


def test_third_open_pickup_is_refused_until_one_is_settled(store: Store) -> None:  # noqa: F811
    first, second = (_pickup(store).json()["order_number"] for _ in range(2))
    refused = _pickup(store)
    assert refused.status_code == 422
    assert "Você já tem 2 pedidos para pagar na retirada" in refused.json()["error"]["message"]
    # Recusar nao mexe no estoque nem esvazia o carrinho, e o pagamento online continua livre
    assert store.stock() == 3 and store.cart() == {1: 1}
    assert store.checkout(fulfillment_mode="store_pickup").status_code == 201

    for number, status in ((first, "delivered"), (second, "cancelled")):
        _set_status(store, number, status)
        assert store.checkout(**PICKUP).status_code == 201
        store.add(1)
        assert store.checkout(**PICKUP).status_code == 422


def test_manager_changes_the_limit(store: Store) -> None:  # noqa: F811
    assert _pickup(store).status_code == 201
    manager = TestClient(store.client.app)
    login_admin_with_2fa(manager)
    assert manager.get(LIMIT_URL).json() == {"days": 3, "max_open": 2}
    assert manager.put(LIMIT_URL, json={"days": 4, "max_open": 1}).json() == {"days": 4, "max_open": 1}
    for wrong in (0, 51, "muitos"):
        assert manager.put(LIMIT_URL, json={"days": 4, "max_open": wrong}).status_code == 422
    assert "Você já tem 1 pedido para" in _pickup(store).json()["error"]["message"]
    # Salvar so o prazo nao apaga o limite
    assert manager.put(LIMIT_URL, json={"days": 6}).json() == {"days": 6, "max_open": 1}


def _shopper(shop: Store, email: str, *, confirmed: bool) -> TestClient:
    client = TestClient(shop.client.app)
    register_customer_with_2fa(
        client, {"email": email, "password": "Trilho!Verde82x", "full_name": "Pessoa Nova", "phone": "11911112222"}
    )
    with shop.db() as db:
        user = db.scalar(select(User).where(User.email == email))
        user.phone_verified_at = utc_now() if confirmed else None
        db.commit()
    return client


def _buy(client: TestClient) -> int:
    client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    body = {**PICKUP, "customer_name": "Pessoa Nova", "customer_phone": "11911112222"}
    return client.post("/api/v1/checkout", json=body).status_code


def test_second_account_shares_the_limit_only_with_a_confirmed_number(store: Store) -> None:  # noqa: F811
    first = _shopper(store, "a@teste.com", confirmed=True)
    assert [_buy(first), _buy(first)] == [201, 201]
    assert _buy(_shopper(store, "b@teste.com", confirmed=True)) == 422
    # Quem so digitou o numero de outra pessoa nao e bloqueado por ela, nem a bloqueia
    assert _buy(_shopper(store, "c@teste.com", confirmed=False)) == 201


def test_two_accounts_at_the_same_moment_respect_the_limit(  # noqa: F811
    store: Store, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """As duas passam juntas pela primeira conferencia; a segunda, com a pessoa travada, segura uma."""
    accounts = [_shopper(store, f"{name}@teste.com", confirmed=True) for name in "ab"]
    assert _buy(accounts[0]) == 201
    barrier = Barrier(2)
    check = order_service.check_open_pickups

    def both_pass_the_first(db: Session, customer: User, *, lock: bool = False) -> None:
        check(db, customer, lock=lock)
        if not lock:
            barrier.wait(10)

    monkeypatch.setattr(order_service, "check_open_pickups", both_pass_the_first)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(_buy, accounts)) == [201, 422]
    assert store.stock() == 3
