"""O dinheiro voltou no Mercado Pago e a loja nao anotou: o processo de fundo conclui, sem devolver em dobro."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import threading
from threading import Barrier
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings
from app.core import lifespan
from app.core.workers import runner
from app.database.base import utc_now
from app.database.models import (
    AuditLog,
    MercadoPagoConnection,
    NotificationDispatchLog,
    Order,
    PaymentRefund,
    PaymentTransaction,
    User,
)
from app.exceptions import DomainValidationError
from app.main import create_app
from app.services import order_notice_queue, refund_service
from app.services.refund_service import finish_interrupted_refunds, refund_order, refund_summary
from tests.seed_fixtures import login_admin_with_2fa, unlock_security
from tests.test_admin_orders import Refunds, fresh_code, paid_order, refund, refunds  # noqa: F401
from tests.test_cart_survives_payment import Store, store  # noqa: F401


class Bank:
    """Recusa todos os commits a partir da resposta do Mercado Pago."""

    def __init__(self, mp: Refunds) -> None:
        self.armed = self.refusing = False

        def api(request: httpx.Request) -> httpx.Response:
            response = mp.api(request)
            self.refusing = self.armed and request.url.path.endswith("/refunds")
            return response

        self.transport = httpx.MockTransport(api)

    def refuse(self, _session: Session) -> None:
        if self.refusing:
            raise OperationalError("COMMIT", {}, Exception("database is locked"))


@pytest.fixture
def bank(refunds: Refunds) -> Iterator[Bank]:  # noqa: F811
    bank = Bank(refunds)
    event.listen(Session, "before_commit", bank.refuse)
    yield bank
    event.remove(Session, "before_commit", bank.refuse)


@pytest.fixture
def owner(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    told: list[str] = []
    monkeypatch.setattr(order_notice_queue, "notify_owner", lambda *_a, body, **_k: bool(told.append(body)) or True)
    return told


def _ask(shop: Store, order: dict, transport: httpx.BaseTransport, amount: str | None = None) -> dict[str, Any]:
    with shop.db() as db:
        return refund_order(
            db,
            shop.settings,
            order=db.scalar(select(Order).where(Order.order_number == order["order_number"])),
            amount=Decimal(amount) if amount else None,
            reason="Cliente desistiu",
            actor=db.scalar(select(User).where(User.role == "admin")),
            audit={},
            mp_transport=transport,
        )


def _interrupt(shop: Store, bank: Bank, order: dict, amount: str | None = None) -> None:
    """Estorno que saiu no provedor e cuja gravacao na loja falhou."""
    bank.armed = True
    with pytest.raises(OperationalError):
        _ask(shop, order, bank.transport, amount)
    bank.armed = bank.refusing = False


def _later(shop: Store, minutes: int = 4, **created: timedelta) -> None:
    values: dict[str, Any] = {"updated_at": utc_now() - timedelta(minutes=minutes)}
    if created:
        values["created_at"] = utc_now() - timedelta(**created)
    with shop.db() as db:
        db.execute(update(PaymentRefund).where(PaymentRefund.status == "processing").values(**values))
        db.commit()


def _finish(shop: Store, transport: httpx.BaseTransport) -> int:
    with shop.db() as db:
        return finish_interrupted_refunds(db, shop.settings, mp_transport=transport)


def _statuses(shop: Store) -> list[str]:
    with shop.db() as db:
        return list(db.scalars(select(PaymentRefund.status).order_by(PaymentRefund.id)))


def _count(shop: Store, action: str) -> int:
    with shop.db() as db:
        return db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == action)) or 0


def _told_customer(shop: Store) -> int:
    with shop.db() as db:
        told = NotificationDispatchLog.event_type == "order_refunded"
        return db.scalar(select(func.count(NotificationDispatchLog.id)).where(told)) or 0


def _together(*actions: Callable[[], Any]) -> list[Any]:
    barrier = Barrier(len(actions))

    def run(action: Callable[[], Any]) -> Any:
        barrier.wait(10)
        return action()

    with ThreadPoolExecutor(len(actions)) as pool:
        return list(pool.map(run, actions))


def test_money_left_and_the_store_finishes_alone(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order)
    assert _statuses(store) == ["processing"] and store.orders()[order["order_number"]] == ("confirmed", "paid")
    # Antes do prazo quem pediu ainda pode estar na chamada
    assert _finish(store, bank.transport) == 0 and len(refunds.calls) == 1
    _later(store)
    assert _finish(store, bank.transport) == 1
    assert len(refunds.calls) == 1 and len(refunds.done) == 1  # a consulta achou: nada foi pedido de novo
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded") and store.stock() == 5
    # Nada disso acontece outra vez
    _later(store)
    assert _finish(store, bank.transport) == 0 and len(refunds.calls) == 1 and store.stock() == 5
    assert _count(store, "payment.refund_approved") == 1 and len(owner) == 1 and _told_customer(store) == 1
    with store.db() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "payment.refund_approved"))
        assert log.actor_channel == "system" and log.after_json["reason"] == "Cliente desistiu"


def test_two_rounds_at_the_same_time_finish_once(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order)
    _later(store)
    assert sorted(_together(*[lambda: _finish(store, bank.transport)] * 2)) == [0, 1]
    assert len(refunds.calls) == 1 and len(refunds.done) == 1
    assert _count(store, "payment.refund_approved") == 1 and store.stock() == 5 and len(owner) == 1


def test_manager_and_background_together_finish_once(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], monkeypatch  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order)
    _later(store)
    apply, barrier = refund_service._apply_refund, Barrier(2)

    def both_got_the_answer(*args: Any, **kwargs: Any) -> Any:
        barrier.wait(10)
        return apply(*args, **kwargs)

    monkeypatch.setattr(refund_service, "_apply_refund", both_got_the_answer)
    _together(lambda: _finish(store, bank.transport), lambda: _ask(store, order, bank.transport))
    assert len(refunds.done) == 1 and _statuses(store) == ["approved"] and store.stock() == 5
    assert _count(store, "payment.refund_approved") == 1 and len(owner) == 1 and _told_customer(store) == 1


def test_partial_refund_is_finished_and_the_next_one_is_another(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    total = Decimal(order["total_amount"])
    _interrupt(store, bank, order, "10.00")
    # Com um em aberto, outro valor nao passa
    with pytest.raises(DomainValidationError):
        _ask(store, order, bank.transport, "20.00")
    _later(store)
    assert _finish(store, bank.transport) == 1
    assert store.orders()[order["order_number"]] == ("confirmed", "paid") and store.stock() == 3
    _interrupt(store, bank, order)
    _later(store)
    assert _finish(store, bank.transport) == 1
    assert len(refunds.done) == 2 and [body for _key, body in refunds.calls] == [
        {"amount": 10.0}, {"amount": float(total - 10)},
    ]
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded") and store.stock() == 5
    with store.db() as db:
        assert refund_summary(db, db.scalar(select(Order)))["refunded_amount"] == float(total)


def test_real_refusal_closes_and_can_be_asked_again(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    refunds.fail_with = 500  # sem resposta clara na primeira vez
    login_admin_with_2fa(store.client)
    assert refund(store, order, fresh_code(store)).status_code == 502
    _later(store)
    refunds.fail_with = 400
    assert _finish(store, bank.transport) == 0
    assert _statuses(store) == ["failed"] and _count(store, "payment.refund_failed") == 1
    assert store.orders()[order["order_number"]] == ("confirmed", "paid") and store.stock() == 3 and not owner
    _later(store)
    assert _finish(store, bank.transport) == 0 and len(refunds.calls) == 2
    refunds.fail_with = None
    assert refund(store, order, fresh_code(store)).status_code == 200 and len(refunds.done) == 1


@pytest.mark.parametrize("problem", [401, 503, "disconnected"])
def test_what_says_nothing_about_the_money_keeps_it_open(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], problem: int | str  # noqa: F811
) -> None:
    """Dar por recusado aqui liberaria um segundo estorno com outra chave."""
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    _later(store)
    if problem == "disconnected":
        with store.db() as db:
            db.execute(update(MercadoPagoConnection).values(mp_user_id="999"))
            db.commit()
    else:
        refunds.list_fails = int(problem)
    assert _finish(store, bank.transport) == 0
    if problem == "disconnected":
        with pytest.raises(DomainValidationError):
            _ask(store, order, bank.transport, "10.00")
    assert _statuses(store) == ["processing"] and _count(store, "payment.refund_failed") == 0
    assert _finish(store, bank.transport) == 0  # espera o intervalo antes de insistir
    refunds.list_fails = None
    with store.db() as db:
        db.execute(update(MercadoPagoConnection).values(mp_user_id="501"))
        db.commit()
    _later(store)
    assert _finish(store, bank.transport) == 1 and len(refunds.done) == 1


def test_mercadopago_notice_that_came_first_does_not_restock_twice(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order)
    store.pay(order, "10", "refunded")
    store.notify("10")
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded") and store.stock() == 5
    _later(store)
    assert _finish(store, bank.transport) == 1
    assert store.stock() == 5 and len(refunds.done) == 1 and _statuses(store) == ["approved"]


def _detail(shop: Store, order: dict) -> dict[str, Any]:
    return shop.client.get(f"/api/v1/admin/orders/{order['order_number']}").json()["refund"]


def _close(shop: Store, order: dict, *, returned: bool, code: str | None = None, **more: object) -> httpx.Response:
    return shop.client.post(
        f"/api/v1/admin/order-refunds/{order['order_number']}/close",
        json={"code": code or fresh_code(shop), "returned": returned, **more},
    )


def _disconnect(shop: Store) -> None:
    with shop.db() as db:
        db.execute(update(MercadoPagoConnection).values(mp_user_id="999"))
        db.commit()


@pytest.mark.parametrize("who", ["person", "background"])
def test_forgotten_key_never_returns_the_money_twice(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], who: str  # noqa: F811
) -> None:
    """Depois de um dia o Mercado Pago ja esqueceu a chave: repetir seria outro estorno."""
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    _later(store, minutes=61, hours=25)
    refunds.done = {"chave esquecida": next(iter(refunds.done.values()))}
    login_admin_with_2fa(store.client)
    if who == "person":
        assert refund(store, order, fresh_code(store), amount="10.00").status_code == 200
    else:
        assert _finish(store, bank.transport) == 1
    assert len(refunds.done) == 1 and _statuses(store) == ["approved"] and len(owner) == 1
    assert _detail(store, order)["refunded_amount"] == 10.0


def test_after_a_day_a_person_decides(store: Store, refunds: Refunds, bank: Bank, owner: list[str]) -> None:  # noqa: F811
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    refunds.done.clear()  # o Mercado Pago nao tem esse estorno
    login_admin_with_2fa(store.client)
    _later(store)
    assert _detail(store, order)["pending"] == {"id": 1, "amount": 10.0, "can_close": False}
    assert _close(store, order, returned=False).status_code == 422  # o sistema ainda resolve sozinho
    _later(store, minutes=61, hours=25)
    assert _finish(store, bank.transport) == 0 and len(refunds.calls) == 1
    unlock_security(store.client)
    assert store.client.get("/api/v1/admin/store/system-health").json()["refunds_without_answer"] == 1
    assert _detail(store, order)["pending"] == {"id": 1, "amount": 10.0, "can_close": True}
    # Nem a pessoa consegue repetir com a chave velha
    again = refund(store, order, fresh_code(store), amount="10.00")
    assert again.status_code == 422 and "informe se o dinheiro voltou" in again.text and len(refunds.calls) == 1
    # Encerrar pede um codigo novo, e errado nao muda nada
    assert _close(store, order, returned=False, code="000000").status_code == 401 and _statuses(store) == ["processing"]
    done = _close(store, order, returned=False)
    assert done.status_code == 200 and done.json()["returned"] is False and _statuses(store) == ["failed"]
    assert _count(store, "payment.refund_marked_not_returned") == 1 and not owner
    assert _close(store, order, returned=True).status_code == 422
    assert refund(store, order, fresh_code(store), amount="10.00").status_code == 200
    assert len(refunds.done) == 1 and _statuses(store) == ["failed", "approved"]


def test_disconnected_account_can_be_closed_as_returned(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order)
    _disconnect(store)
    _later(store, hours=1)
    login_admin_with_2fa(store.client)
    assert _detail(store, order)["pending"]["can_close"] is True
    done = _close(store, order, returned=True)
    assert done.status_code == 200 and done.json()["confirmed_by_mercadopago"] is False
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded") and store.stock() == 5
    assert _count(store, "payment.refund_marked_returned") == 1 and len(owner) == 1 and _told_customer(store) == 1
    with store.db() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "payment.refund_marked_returned"))
        assert log.actor_user_id and log.after_json["mercadopago_check"] == "unavailable"


def test_mercadopago_answer_beats_the_word_of_the_person(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    _later(store, hours=25)
    login_admin_with_2fa(store.client)
    done = _close(store, order, returned=False).json()
    assert done["returned"] and done["confirmed_by_mercadopago"] and _statuses(store) == ["approved"]


def test_repeating_a_refund_that_already_finished_opens_no_other(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    """A tela ficou aberta enquanto o sistema terminava sozinho."""
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    _interrupt(store, bank, order, "10.00")
    shown = _detail(store, order)["pending"]["id"]
    _later(store)
    assert _finish(store, bank.transport) == 1
    late = refund(store, order, fresh_code(store), amount="10.00", repeat_id=shown)
    assert late.status_code == 422 and "já terminou" in late.text
    assert len(refunds.done) == 1 and _statuses(store) == ["approved"] and len(owner) == 1


def test_refund_that_finishes_in_the_middle_of_the_request_opens_no_other(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], monkeypatch  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    _later(store)
    check = refund_service.validate_refund_request

    def slow(db: Session, *args: Any, **kwargs: Any) -> Decimal:
        value = check(db, *args, **kwargs)
        db.rollback()
        assert _finish(store, bank.transport) == 1
        return value

    monkeypatch.setattr(refund_service, "validate_refund_request", slow)
    with pytest.raises(DomainValidationError, match="já terminou"):
        _ask(store, order, bank.transport, "10.00")
    assert len(refunds.done) == 1 and _statuses(store) == ["approved"]


@pytest.mark.parametrize("trouble", [503, 429, "tempo esgotado", "formato"])
def test_not_returned_needs_the_mercadopago_answer(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], trouble: int | str  # noqa: F811
) -> None:
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    _interrupt(store, bank, order, "10.00")
    _later(store, minutes=61, hours=25)

    def api(request: httpx.Request) -> httpx.Response:
        if request.method != "GET" or not request.url.path.endswith("/refunds"):
            return refunds.api(request)
        if trouble == "tempo esgotado":
            raise httpx.ReadTimeout("x")
        return httpx.Response(trouble if isinstance(trouble, int) else 200, json={"results": []})

    store.client.app.state.mercadopago_http_transport = httpx.MockTransport(api)
    refused = _close(store, order, returned=False)
    assert refused.status_code == 422 and "Tente mais tarde" in refused.text
    assert _statuses(store) == ["processing"] and len(refunds.done) == 1


def test_returned_by_other_means_has_to_be_said(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    _interrupt(store, bank, order)
    refunds.done.clear()
    _later(store, minutes=61, hours=25)
    first = _close(store, order, returned=True)
    assert first.status_code == 422 and "outro meio" in first.text and _statuses(store) == ["processing"]
    assert store.orders()[order["order_number"]] == ("confirmed", "paid") and not owner
    assert _close(store, order, returned=True, outside=True).status_code == 200
    assert _statuses(store) == ["approved"] and store.stock() == 5


def test_two_partials_of_the_same_value_are_not_mixed_up(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _ask(store, order, bank.transport, "10.00")
    refunds.fail_with = 503  # o segundo nem chegou a ser feito
    with pytest.raises(Exception, match="não confirmou"):
        _ask(store, order, bank.transport, "10.00")
    refunds.fail_with = None
    _later(store)
    assert _finish(store, bank.transport) == 1
    assert refunds.calls[1] == refunds.calls[2] and len(refunds.done) == 2
    _interrupt(store, bank, order, "10.00")  # o terceiro foi feito e nao anotado
    _later(store)
    assert _finish(store, bank.transport) == 1 and len(refunds.calls) == 4 and len(refunds.done) == 3
    with store.db() as db:
        assert list(db.scalars(select(PaymentRefund.provider_refund_id).order_by(PaymentRefund.id))) == ["1", "2", "3"]


def test_refund_made_by_hand_before_ours_is_not_ours(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    refunds.done["no site do Mercado Pago"] = {
        "id": 77, "status": "approved", "amount": 10, "date_created": (utc_now() - timedelta(days=2)).isoformat(),
    }
    refunds.fail_with = 503
    with pytest.raises(Exception, match="não confirmou"):
        _ask(store, order, bank.transport, "10.00")
    refunds.fail_with = None
    _later(store)
    assert _finish(store, bank.transport) == 1 and len(refunds.calls) == 2 and len(refunds.done) == 2


@pytest.mark.parametrize("final", ["approved", "rejected"])
def test_refund_under_review_finishes_when_mercadopago_decides(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str], final: str  # noqa: F811
) -> None:
    order = paid_order(store)
    review = {"id": 9, "status": "in_process", "amount": 10, "date_created": utc_now().isoformat()}
    asked: list[str] = []

    def api(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/refunds"):
            return refunds.api(request)
        asked.append(request.method)
        return httpx.Response(200, json=[review]) if request.method == "GET" else httpx.Response(201, json=review)

    transport = httpx.MockTransport(api)
    with pytest.raises(Exception, match="não confirmou"):
        _ask(store, order, transport, "10.00")
    _later(store, minutes=61, hours=30)
    assert _finish(store, transport) == 0 and _statuses(store) == ["processing"]
    login_admin_with_2fa(store.client)
    store.client.app.state.mercadopago_http_transport = transport
    waiting = _close(store, order, returned=False)
    assert waiting.status_code == 422 and "ainda está analisando" in waiting.text
    review["status"] = final
    _later(store, minutes=61)
    assert _finish(store, transport) == int(final == "approved")
    assert _statuses(store) == ["approved" if final == "approved" else "failed"] and asked.count("POST") == 1


@pytest.mark.parametrize("body", ["[]", "null", '"ok"', "[1]", '[{"id": 5, "amount": {}}]', "nada"])
def test_strange_answer_keeps_it_open_and_does_not_stop_the_others(
    store: Store, refunds: Refunds, bank: Bank, body: str  # noqa: F811
) -> None:
    def strange(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/refunds"):
            return refunds.api(request)
        if request.method == "POST" or body != "[]":
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=[])

    with pytest.raises(Exception, match="não confirmou"):
        _ask(store, paid_order(store), httpx.MockTransport(strange))
    _later(store)
    assert _finish(store, httpx.MockTransport(strange)) == 0 and _statuses(store) == ["processing"]


def test_screen_and_server_agree_on_the_pending_value(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    order = paid_order(store)
    _interrupt(store, bank, order, "10.00")
    login_admin_with_2fa(store.client)
    assert _detail(store, order)["pending"]["amount"] == 10.0
    for body in ({}, {"amount": "5.00"}):
        refused = refund(store, order, fresh_code(store), **body)
        assert refused.status_code == 422 and "R$ 10,00 sem confirmação" in refused.text
    assert len(refunds.calls) == 1
    assert refund(store, order, fresh_code(store), amount="10.00").json()["refunded_now"] == 10.0


def test_simulated_mode_never_closes_a_real_refund(store: Store, refunds: Refunds, bank: Bank) -> None:  # noqa: F811
    order = paid_order(store)
    refunds.fail_with = 503
    with pytest.raises(Exception, match="não confirmou"):
        _ask(store, order, bank.transport)
    with store.db() as db:
        db.execute(update(MercadoPagoConnection).values(is_active=False))
        db.add(MercadoPagoConnection(connection_mode="local_sandbox", is_active=True))
        db.commit()
    _later(store)
    _finish(store, bank.transport)
    assert _statuses(store) == ["processing"] and store.orders()[order["order_number"]] == ("confirmed", "paid")


def test_success_wins_over_a_refusal_of_the_same_request(
    store: Store, refunds: Refunds, bank: Bank, owner: list[str]  # noqa: F811
) -> None:
    """Uma tentativa foi recusada e a outra, com a mesma chave, passou: o dinheiro saiu."""
    order = paid_order(store)
    answer = refunds.api

    def refused_meanwhile(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if request.url.path.endswith("/refunds"):
            with store.db() as db:
                db.execute(update(PaymentRefund).values(status="failed", error_detail="Recusado"))
                db.commit()
        return response

    _ask(store, order, httpx.MockTransport(refused_meanwhile))
    assert _statuses(store) == ["approved"] and store.orders()[order["order_number"]] == ("cancelled", "refunded")
    with store.db() as db:
        assert db.scalar(select(PaymentRefund.error_detail)) is None
        assert db.scalar(select(PaymentTransaction.status)) == "refunded"


def test_store_and_worker_call_it_in_every_round(test_settings: Settings, monkeypatch) -> None:
    """Sem Redis e a loja quem cuida; com Redis, o worker tambem."""
    called: list[str] = []
    done = threading.Event()

    def seen(name: str) -> Callable[..., int]:
        return lambda *_a, **_k: called.append(name) or done.set() or 0

    for name in ("run_mercadopago_maintenance", "run_store_maintenance"):
        monkeypatch.setattr(lifespan, name, lambda *_a, **_k: None)
        monkeypatch.setattr(runner, name, lambda *_a, **_k: None)
    monkeypatch.setattr(lifespan, "finish_interrupted_refunds", seen("loja"))
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds, *args: real_sleep(min(seconds, 0.05), *args))
    settings = Settings(**{**test_settings.model_dump(), "app_env": "development"}, _env_file=None)
    with TestClient(create_app(settings=settings)):
        assert done.wait(20)

    def stop(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "finish_interrupted_refunds", seen("worker"))
    monkeypatch.setattr(runner, "create_redis_client", lambda _settings: object())
    monkeypatch.setattr(runner, "publish_worker_heartbeat", lambda *_a, **_k: None)
    monkeypatch.setattr(runner, "reconcile_queued_ai_jobs", lambda *_a, **_k: None)
    monkeypatch.setattr(runner, "process_next_redis_job", stop)
    monkeypatch.setattr(runner.signal, "signal", lambda *_a: None)
    with pytest.raises(KeyboardInterrupt):
        runner.run_worker_forever(settings)
    assert set(called) == {"loja", "worker"}


@pytest.mark.parametrize("error", [AttributeError, KeyError, RuntimeError])
def test_background_loop_survives_any_error(test_settings: Settings, monkeypatch, error: type[Exception]) -> None:
    rounds: list[int] = []
    twice = threading.Event()

    def broken(*_args: object, **_kwargs: object) -> None:
        rounds.append(1)
        if len(rounds) > 1:
            twice.set()
        raise error("resposta estranha")

    monkeypatch.setattr(lifespan, "finish_interrupted_refunds", broken)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds, *args: real_sleep(min(seconds, 0.05), *args))
    settings = Settings(**{**test_settings.model_dump(), "app_env": "development"}, _env_file=None)
    with TestClient(create_app(settings=settings)):
        assert twice.wait(20)
