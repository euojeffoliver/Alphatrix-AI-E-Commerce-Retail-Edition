"""O aviso do pagamento e gravado junto com ele: queda do servidor nao deixa ninguem sem saber."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import func, select, update

from app.database.base import utc_now
from app.database.models import NotificationDispatchLog, Order, PendingOrderNotice
from app.services import mercadopago_service, order_notice_queue
from app.services.order_notice_queue import send_overdue_notices
from app.services.store_maintenance import run_store_maintenance
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401


class ServerDied(BaseException):
    """Como uma queda: nenhum `except Exception` consegue tratar."""


@pytest.fixture
def ready(whatsapp: WhatsApp) -> WhatsApp:  # noqa: F811
    whatsapp.connect()
    whatsapp.recipient("sales_reservation", SALES)
    whatsapp.recipient("courier", COURIER)
    return whatsapp


def _reconcile(shop: Store, whats: WhatsApp, payment_id: str) -> dict[str, object]:
    with shop.db() as db:
        return mercadopago_service.reconcile_mercadopago_payment(
            db,
            shop.settings,
            data_id=payment_id,
            event_id=f"evento-{payment_id}",
            wuzapi_transport=whats.transport,
            mp_transport=shop.client.app.state.mercadopago_http_transport,
        )


def _pay_and_die(shop: Store, whats: WhatsApp, monkeypatch: pytest.MonkeyPatch) -> str:
    shop.add(2)
    order = shop.checkout().json()
    shop.pay(order, "10")

    def die(*_args: object, **_kwargs: object) -> None:
        raise ServerDied

    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(mercadopago_service, "deliver_notices", die)
        _reconcile(shop, whats, "10")
    assert shop.orders()[order["order_number"]] == ("confirmed", "paid") and not whats.sent
    return order["order_number"]


def _waiting(shop: Store) -> int:
    with shop.db() as db:
        return db.scalar(select(func.count(PendingOrderNotice.id))) or 0


def _sweep(shop: Store, whats: WhatsApp, *, later: bool = True) -> int:
    with shop.db() as db:
        if later:
            db.execute(update(PendingOrderNotice).values(next_try_at=utc_now() - timedelta(seconds=1)))
            db.commit()
        return send_overdue_notices(db, shop.settings, wuzapi_transport=whats.transport)


def _counts(whats: WhatsApp) -> tuple[int, int, int]:
    return len(whats.to(SALES)), len(whats.to(COURIER)), len(whats.to(CUSTOMER))


def test_normal_payment_sends_once_and_leaves_nothing_waiting(store: Store, ready: WhatsApp) -> None:  # noqa: F811
    _paid_order(store, ready)
    assert _counts(ready) == (1, 0, 1) and _waiting(store) == 0
    assert _sweep(store, ready) == 0 and _counts(ready) == (1, 0, 1)


def test_crash_right_after_the_payment_still_warns_everyone_once(
    store: Store, ready: WhatsApp, monkeypatch  # noqa: F811
) -> None:
    number = _pay_and_die(store, ready, monkeypatch)
    assert _waiting(store) == 2
    # O Mercado Pago repete o aviso, mas para ele o pagamento ja foi tratado
    assert _reconcile(store, ready, "10")["status"] == "duplicate_ignored" and not ready.sent
    # Antes do prazo o processo de fundo nao se mete: quem gravou pode estar enviando
    assert _sweep(store, ready, later=False) == 0
    with store.db() as db:
        db.execute(update(PendingOrderNotice).values(next_try_at=utc_now() - timedelta(seconds=1)))
        db.commit()
        run_store_maintenance(db, store.settings, wuzapi_transport=ready.transport)
    assert _counts(ready) == (1, 0, 1) and _waiting(store) == 0
    assert all(number in body for _phone, body in ready.sent)


def test_crash_between_messages_only_sends_the_missing_ones(
    store: Store, ready: WhatsApp, monkeypatch  # noqa: F811
) -> None:
    store.add(2)
    store.pay(store.checkout().json(), "10")
    send = order_notice_queue._send

    def die_at_customer(db, settings, notice, order, transport):  # type: ignore[no-untyped-def]
        if notice.kind == "paid_customer":
            raise ServerDied
        return send(db, settings, notice, order, transport)

    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(order_notice_queue, "_send", die_at_customer)
        _reconcile(store, ready, "10")
    assert _counts(ready) == (1, 0, 0)
    assert _sweep(store, ready) == 1
    assert _counts(ready) == (1, 0, 1)


def test_two_processes_never_send_the_same_notice(store: Store, ready: WhatsApp, monkeypatch) -> None:  # noqa: F811
    _pay_and_die(store, ready, monkeypatch)
    with store.db() as db:
        db.execute(update(PendingOrderNotice).values(next_try_at=utc_now() - timedelta(seconds=1)))
        db.commit()
    barrier = Barrier(2)
    deliver = order_notice_queue._deliver_now

    def together(*args, **kwargs):  # type: ignore[no-untyped-def]
        barrier.wait(10)
        return deliver(*args, **kwargs)

    # Os dois ja leram a mesma lista quando comecam a enviar
    monkeypatch.setattr(order_notice_queue, "_deliver_now", together)
    with ThreadPoolExecutor(2) as pool:
        sent = list(pool.map(lambda _n: _sweep(store, ready, later=False), range(2)))
    assert sum(sent) == 2 and _counts(ready) == (1, 0, 1)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"status": "cancelled"}, (0, 0, 0)),
        ({"payment_status": "refunded"}, (0, 0, 0)),
        ({"status": "delivered"}, (0, 0, 1)),  # separar e entregar ja aconteceu
    ],
)
def test_late_notice_respects_what_happened_since(
    store: Store, ready: WhatsApp, monkeypatch, values, expected  # noqa: F811
) -> None:
    _pay_and_die(store, ready, monkeypatch)
    with store.db() as db:
        db.execute(update(Order).values(**values))
        db.commit()
    _sweep(store, ready)
    assert _counts(ready) == expected and _waiting(store) == 0


def test_error_never_undoes_the_payment_and_shows_after_five_tries(
    store: Store, ready: WhatsApp, monkeypatch  # noqa: F811
) -> None:
    def broken(*_args: object) -> None:
        raise RuntimeError("texto nao montou")

    monkeypatch.setattr(order_notice_queue, "_send", broken)
    number = _paid_order(store, ready)
    assert _waiting(store) == 2
    for _ in range(3):
        _sweep(store, ready)
    assert _waiting(store) == 2
    _sweep(store, ready)
    assert _waiting(store) == 0 and not ready.sent
    with store.db() as db:
        failed = db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.status == "failed")).all()
        assert {(log.event_type, log.reference_code) for log in failed} == {
            (kind, number) for kind in ("paid_staff", "paid_customer")
        }


def test_dispute_warning_also_survives(store: Store, ready: WhatsApp, monkeypatch) -> None:  # noqa: F811
    number = _paid_order(store, ready)
    ready.sent.clear()
    store.payments["10"]["status"] = "charged_back"

    def die(*_args: object, **_kwargs: object) -> None:
        raise ServerDied

    with monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(mercadopago_service, "deliver_notices", die)
        _reconcile(store, ready, "10")
    assert _sweep(store, ready) == 1
    [warning] = ready.to(SALES)
    assert "PRECISA DE REVISAO" in warning and "chargeback" in warning and number in warning


def test_new_pickup_order_reaches_the_store_after_a_crash(
    store: Store, ready: WhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from app.database.models import User
    from app.schemas.order import CheckoutRequest
    from app.services import order_service
    from tests.seed_fixtures import TEST_CUSTOMER_EMAIL

    def die(*_args: object, **_kwargs: object) -> None:
        raise ServerDied

    store.add(1)
    payload = CheckoutRequest(
        fulfillment_mode="store_pickup",
        payment_method="pickup_pix",
        customer_name="Cliente Teste",
        customer_phone="11999998888",
    )
    with store.db() as db, monkeypatch.context() as patch, pytest.raises(ServerDied):
        patch.setattr(order_service, "deliver_notices", die)
        order_service.place_order(
            db,
            user=db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL)),
            cart_token=None,
            payload=payload,
            settings=store.settings,
        )
    assert _waiting(store) == 2 and not ready.sent
    _sweep(store, ready)
    message = ready.to(SALES)[0]
    assert "PIX na retirada" in message and "Cliente Teste" in message
    assert _waiting(store) == 0 and _counts(ready) == (1, 0, 1)


def test_ready_and_refund_notices_survive_a_crash(
    store: Store, ready: WhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    from app.database.models import PaymentRefund, User
    from app.services import order_admin_service, refund_service

    def die(*_args: object, **_kwargs: object) -> None:
        raise ServerDied

    number = _paid_order(store, ready, fulfillment_mode="store_pickup")
    ready.sent.clear()
    with store.db() as db, monkeypatch.context() as patch:
        order = db.scalar(select(Order).where(Order.order_number == number))
        admin = db.scalar(select(User).where(User.role == "admin"))
        patch.setattr(order_admin_service, "deliver_notices", die)
        with pytest.raises(ServerDied):
            order_admin_service.change_order_status(
                db, store.settings, order=order, target="ready_for_pickup", actor=admin, actor_channel="admin_web", notify=True
            )
    _sweep(store, ready)
    assert len(ready.to(CUSTOMER)) == 1 and "Pronto para retirada" in ready.to(CUSTOMER)[0]

    owner: list[str] = []
    monkeypatch.setattr(order_notice_queue, "notify_owner", lambda *_a, body, **_k: bool(owner.append(body)) or True)
    with store.db() as db, monkeypatch.context() as patch:
        order = db.scalar(select(Order).where(Order.order_number == number))
        admin = db.scalar(select(User).where(User.role == "admin"))
        patch.setattr(refund_service, "_call_provider", lambda *_a, **_k: "devolucao-1")
        patch.setattr(refund_service, "deliver_notices", die)
        with pytest.raises(ServerDied):
            refund_service.refund_order(
                db, store.settings, order=order, amount=None, reason="Desistiu", actor=admin, audit={}
            )
        assert db.scalar(select(func.count(PaymentRefund.id)).where(PaymentRefund.status == "approved")) == 1
    _sweep(store, ready)
    assert "Valor devolvido" in ready.to(CUSTOMER)[1]
    assert len(owner) == 1 and "Desistiu" in owner[0] and _waiting(store) == 0


def test_late_step_notice_is_dropped_when_the_order_moved_on(store: Store, ready: WhatsApp) -> None:  # noqa: F811
    number = _paid_order(store, ready, fulfillment_mode="store_pickup")
    ready.sent.clear()
    with store.db() as db:
        order = db.scalar(select(Order).where(Order.order_number == number))
        order_notice_queue.queue_order_step(db, order, "ready")
        order.status = "cancelled"
        db.commit()
    _sweep(store, ready)
    assert not ready.sent and _waiting(store) == 0
