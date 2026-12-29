"""Duas pessoas no mesmo segundo, no SQLite e no PostgreSQL.

O PostgreSQL trava linha por linha, e nao o banco inteiro, entao a disputa e outra. A parte dele roda
quando existe TEST_POSTGRES_URL (no CI, sempre), em um banco criado pelas migracoes e apagado no fim.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from pathlib import Path
import secrets
from threading import Barrier
from typing import Any
from uuid import uuid4

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.engine import make_url

from app.config import Settings
from app.core.channels.base import IncomingChannelMessage
from app.database import models as m
from app.database.base import utc_now
from app.exceptions import AlphatrixBaseError, DomainValidationError
from app.main import create_app
from app.schemas.auth import AdminSetupRequest
from app.services import inbound_message_queue, order_service
from app.services import mercadopago_service as mp
from app.services.auth_service import setup_initial_admin
from app.services.operations import reservations
from app.services.security import encrypt_secret
from tests.seed_fixtures import register_customer_with_2fa, seed_database
from tests.test_cart_survives_payment import ADDRESS, Store

ROOT = Path(__file__).resolve().parents[1]
PICKUP = {"fulfillment_mode": "store_pickup", "payment_method": "pickup_pix"}


@pytest.fixture
def new_postgres() -> Iterator[str]:
    server = os.environ.get("TEST_POSTGRES_URL")
    if not server:
        pytest.skip("Defina TEST_POSTGRES_URL para rodar tambem no PostgreSQL.")
    name = f"teste_{secrets.token_hex(6)}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "alembic"))
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        command.upgrade(config, "head")
        yield url
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture(params=["sqlite", "postgresql"])
def empty(request: pytest.FixtureRequest, test_settings: Settings) -> Iterator[Store]:
    settings = test_settings
    if request.param == "postgresql":
        url = request.getfixturevalue("new_postgres")
        settings = Settings(
            **{**test_settings.model_dump(), "database_url": url, "auto_create_schema": False}, _env_file=None
        )
    with TestClient(create_app(settings=settings)) as client:
        assert client.app.state.db_manager.dialect == request.param
        yield Store(client)


@pytest.fixture
def shop(empty: Store) -> Store:
    with empty.db() as db:
        seed_database(db, settings=empty.settings)
        db.execute(update(m.Inventory).values(quantity_available=5, quantity_reserved=0))
        db.add(
            m.MercadoPagoConnection(
                connection_mode="production_token",
                mp_user_id="501",
                sandbox_enabled=False,
                access_token_enc=encrypt_secret("APP_USR-501", empty.settings),
            )
        )
        db.commit()
    return empty


def _together(*actions: Callable[[], Any]) -> list[Any]:
    """Solta todas no mesmo instante. Recusa vira resultado."""
    barrier = Barrier(len(actions))

    def run(action: Callable[[], Any]) -> Any:
        barrier.wait(10)
        try:
            return action()
        except AlphatrixBaseError as exc:
            return exc

    with ThreadPoolExecutor(len(actions)) as pool:
        return list(pool.map(run, actions))


def _shoppers(shop: Store, how_many: int, *, quantity: int = 1) -> list[TestClient]:
    clients = []
    for number in range(how_many):
        client = TestClient(shop.client.app)
        phone = f"1191111000{number}"
        register_customer_with_2fa(
            client,
            {"email": f"p{number}@teste.com", "password": "Trilho!Verde82x", "full_name": "Ana Lima", "phone": phone},
        )
        assert client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": quantity}).status_code < 300
        clients.append(client)
    return clients


def _checkout(client: TestClient, **values: Any) -> Callable[[], httpx.Response]:
    body = {"customer_name": "Ana Lima", "customer_phone": "11911110000", **PICKUP, **values}
    headers = {"Idempotency-Key": f"chk-{uuid4()}"}
    return lambda: client.post("/api/v1/checkout", headers=headers, json=body)


def _codes(results: list[httpx.Response]) -> list[int]:
    return sorted(result.status_code for result in results)


def test_last_unit_goes_to_one_buyer(shop: Store) -> None:
    buyers = _shoppers(shop, 3, quantity=5)
    assert _codes(_together(*[_checkout(buyer) for buyer in buyers])) == [201, 422, 422]
    assert shop.stock() == 0 and len(shop.orders()) == 1


def test_coupon_with_one_use_is_used_once(shop: Store) -> None:
    buyers = _shoppers(shop, 3)
    with shop.db() as db:
        db.add(m.Coupon(code="UNICO", kind="percent", value=Decimal("10"), max_uses=1))
        db.execute(update(m.User).values(phone_verified_at=utc_now()))
        db.commit()
    results = _together(*[_checkout(buyer, coupon_code="UNICO") for buyer in buyers])
    assert _codes(results) == [201, 422, 422]
    with shop.db() as db:
        assert db.scalar(select(func.count(m.Order.id)).where(m.Order.coupon_code == "UNICO")) == 1


def test_same_cart_in_two_tabs_makes_one_order(shop: Store) -> None:
    (buyer,) = _shoppers(shop, 1)
    other_tab = TestClient(shop.client.app, cookies=buyer.cookies)
    codes = _codes(_together(_checkout(buyer), _checkout(other_tab)))
    assert codes[0] == 201 and codes[1] >= 400
    assert len(shop.orders()) == 1 and shop.stock() == 4


def test_same_payment_told_many_times_counts_once(shop: Store) -> None:
    (buyer,) = _shoppers(shop, 1, quantity=2)
    order = _checkout(
        buyer, fulfillment_mode="delivery", payment_method="mercadopago_checkout", shipping_address=ADDRESS
    )().json()
    shop.pay(order, "10")

    def told(event: str) -> str:
        with shop.db() as db:
            return mp.reconcile_mercadopago_payment(
                db, shop.settings, data_id="10", event_id=event, mp_transport=httpx.MockTransport(shop.api)
            )["status"]

    _together(*[lambda event=event: told(event) for event in ("a", "a", "b", "c")])
    assert shop.orders()[order["order_number"]] == ("confirmed", "paid") and shop.stock() == 3
    with shop.db() as db:
        paid = m.AuditLog.action == "mercadopago.payment_approved"
        assert db.scalar(select(func.count(m.AuditLog.id)).where(paid)) == 1
        assert not db.scalar(select(func.count(m.PendingOrderNotice.id)))
        # Um pedido pago avisa o cliente uma vez, mesmo com o WhatsApp desligado
        told_buyer = m.NotificationDispatchLog.event_type == "order_paid"
        assert db.scalar(select(func.count(m.NotificationDispatchLog.id)).where(told_buyer)) == 1


def test_open_pickups_of_one_person_respect_the_limit(shop: Store) -> None:
    (buyer,) = _shoppers(shop, 1)
    assert _checkout(buyer)().status_code == 201
    buyer.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    assert _checkout(buyer)().status_code == 201
    with shop.db() as db:
        user = db.scalar(select(m.User).where(m.User.email == "p0@teste.com"))
        with pytest.raises(DomainValidationError):
            order_service.check_open_pickups(db, user, lock=True)


def test_reservations_of_one_person_respect_the_limit(shop: Store) -> None:
    def reserve(product_id: int) -> str:
        with shop.db() as db:
            return reservations.create_reservation_logic(
                db, product_id=product_id, customer_name="Ana Lima", customer_phone="11 91111-0000", session_id="wa-ana"
            )["reservation_code"]

    results = _together(*[lambda product_id=n: reserve(product_id) for n in range(1, 7)])
    assert sum(isinstance(result, str) for result in results) == 3


def test_only_one_first_admin(empty: Store) -> None:
    def create(name: str) -> Any:
        payload = AdminSetupRequest(email=f"{name}@teste.com", password="Trilho!Verde82x", full_name="Dona da Loja")
        with empty.db() as db:
            return setup_initial_admin(db, payload, empty.settings)

    results = _together(*[lambda name=name: create(name) for name in "abcd"])
    assert sum(isinstance(result, m.User) for result in results) == 1
    with empty.db() as db:
        assert db.scalar(select(func.count(m.User.id))) == 1


def test_customer_message_is_taken_by_one_process(shop: Store) -> None:
    message = IncomingChannelMessage(
        provider="wuzapi", channel="whatsapp_wuzapi", event_id="m1", text="oi", sender_external_id="5511911110000"
    )

    def arrive() -> Any:
        with shop.db() as db:
            return inbound_message_queue.accept_message(db, message, b"{}")

    tickets = _together(arrive, arrive, arrive)
    # Todas apontam para a mesma mensagem guardada, e a senha so vale uma vez
    assert len(set(tickets)) == 1

    def take() -> bool:
        with shop.db() as db:
            return inbound_message_queue._take(db, tickets[0]) is not None

    assert sorted(_together(take, take, take)) == [False, False, True]
