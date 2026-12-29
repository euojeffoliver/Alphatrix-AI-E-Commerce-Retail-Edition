"""Dois toques no mesmo instante valem um so, tambem no SQLite, que ignora FOR UPDATE."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any, Callable

from app.services.mercadopago_connection import connect_mercadopago_local_sandbox
from app.services.mercadopago_service import reconcile_mercadopago_payment
from app.services.order_admin_service import change_order_status
from app.services.order_messages import ORDER_NOTICES_KEY
from app.services.panel_settings_service import set_panel_setting
from app.database.models import Inventory, Order, User
from tests.seed_fixtures import TEST_ADMIN_EMAIL
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, whatsapp  # noqa: F401


def _together(store: Store, action: Callable[[Any], Any], times: int = 4) -> list[Any]:  # noqa: F811
    barrier = Barrier(times)

    def run(_: int) -> Any:
        with store.db() as db:
            barrier.wait()
            return action(db)

    with ThreadPoolExecutor(times) as pool:
        return list(pool.map(run, range(times)))


def _pending_order(store: Store, whatsapp: WhatsApp) -> str:  # noqa: F811
    whatsapp.connect()
    whatsapp.recipient("sales_reservation", SALES)
    whatsapp.recipient("courier", COURIER)
    with store.db() as db:
        admin = db.query(User).filter_by(email=TEST_ADMIN_EMAIL).one()
        connect_mercadopago_local_sandbox(db, store.settings, admin_user=admin)
    store.add(1)
    return store.checkout(payment_method="mercadopago_sandbox").json()["order_number"]


def _pay(store: Store, whatsapp: WhatsApp, number: str) -> None:  # noqa: F811
    _together(
        store,
        lambda db: reconcile_mercadopago_payment(
            db,
            store.settings,
            external_reference=number,
            local_simulation_status="approved",
            wuzapi_transport=whatsapp.transport,
        ),
    )


def test_paying_twice_at_once_sends_each_message_once(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    number = _pending_order(store, whatsapp)
    _pay(store, whatsapp, number)
    assert store.orders()[number] == ("confirmed", "paid")
    assert [len(whatsapp.to(who)) for who in (SALES, COURIER, CUSTOMER)] == [1, 0, 1]


def test_changing_the_same_order_at_once_warns_and_restocks_once(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    number = _pending_order(store, whatsapp)
    _pay(store, whatsapp, number)
    whatsapp.sent.clear()
    with store.db() as db:
        set_panel_setting(db, ORDER_NOTICES_KEY, {"shipped": True, "delivered": True})
        db.commit()
        stock = sum(row.quantity_available for row in db.query(Inventory))

    def move(target: str) -> Callable[[Any], Any]:
        return lambda db: change_order_status(
            db,
            store.settings,
            order=db.query(Order).filter_by(order_number=number).one(),
            target=target,
            actor=None,
            actor_channel="test",
            notify=True,
            wuzapi_transport=whatsapp.transport,
        )

    _together(store, move("preparing"))
    _together(store, move("cancelled"))
    assert ["Pedido: Cancelado" in body for body in whatsapp.to(CUSTOMER)] == [True]
    with store.db() as db:
        assert sum(row.quantity_available for row in db.query(Inventory)) == stock + 1
