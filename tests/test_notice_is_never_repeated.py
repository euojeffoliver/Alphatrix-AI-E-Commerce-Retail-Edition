"""O WhatsApp recebeu e o banco recusou a anotacao: a mensagem nao sai de novo e o gestor fica sabendo."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.database.base import as_utc, utc_now
from app.database.models import NotificationDispatchLog, Order, PaymentRefund, PendingOrderNotice, User
from app.config import Settings
from app.exceptions import ExternalServiceError
from app.services import courier_delivery, order_notice_queue, owner_alerts, staff_notifications
from app.services.order_admin_service import change_order_status
from app.services.staff_notifications import (
    IN_DOUBT,
    dispatch_staff_notification,
    mark_reply,
    retry_pending_notifications,
    send_reply_once,
)
from tests.seed_fixtures import login_admin_with_2fa, unlock_security
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_paid_notice_survives_crash import (  # noqa: F401
    ServerDied,
    _counts,
    _pay_and_die,
    _reconcile,
    _sweep,
    _waiting,
    ready,
)
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401

SECOND_SELLER = "5511966665555"
OWNER = "5511900000000"


class Trouble:
    """Falhas de verdade: o banco recusa o commit seguinte ao envio, ou o processo cai no meio dele."""

    def __init__(self, whats: WhatsApp) -> None:
        self.whats = whats
        self.refused_after_send = 0
        self.refuse_next = 0
        self.before_send: Callable[[str], None] = lambda _phone: None
        self.after_send: Callable[[str], None] = lambda _phone: None
        answer = whats.api

        def api(request: httpx.Request) -> httpx.Response:
            if not request.url.path.endswith("/chat/send/text"):
                return answer(request)
            phone = json.loads(request.content)["Phone"]
            self.before_send(phone)
            response = answer(request)
            if response.status_code == 200:
                self.refuse_next = self.refused_after_send
                self.after_send(phone)
            return response

        whats.transport = httpx.MockTransport(api)
        whats.store.client.app.state.wuzapi_http_transport = whats.transport

    def refuse(self, _session: Session) -> None:
        if self.refuse_next:
            self.refuse_next -= 1
            raise OperationalError("COMMIT", {}, Exception("database is locked"))


@pytest.fixture
def trouble(ready: WhatsApp, monkeypatch: pytest.MonkeyPatch) -> Iterator[Trouble]:  # noqa: F811
    monkeypatch.setattr(staff_notifications, "_SETTLE_WAITS", (0, 0))
    trouble = Trouble(ready)
    event.listen(Session, "before_commit", trouble.refuse)
    yield trouble
    event.remove(Session, "before_commit", trouble.refuse)


def _die(_phone: str) -> None:
    raise ServerDied


def _logs(shop: Store, status: str) -> list[NotificationDispatchLog]:
    with shop.db() as db:
        return list(db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.status == status)))


def _everything_runs_again(shop: Store, whats: WhatsApp) -> None:
    for _ in range(3):
        _sweep(shop, whats)
        whats.retry()


def test_refused_commit_after_the_send_never_repeats_and_shows_up(
    store: Store, ready: WhatsApp, trouble: Trouble  # noqa: F811
) -> None:
    trouble.refused_after_send = 3  # todas as tentativas de anotar
    number = _paid_order(store, ready)
    assert _counts(ready) == (1, 0, 1)
    trouble.refused_after_send = 0
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and _waiting(store) == 0
    doubts = _logs(store, "failed")
    assert len(doubts) == 2 and {(log.reference_code, log.error_message) for log in doubts} == {(number, IN_DOUBT)}
    login_admin_with_2fa(store.client)
    unlock_security(store.client)
    shown = store.client.get("/api/v1/admin/store/system-health").json()["failed_messages"]
    assert [(item["reference"], item["in_doubt"]) for item in shown] == [(number, True)] * 2


def test_short_busy_moment_is_overcome_without_bothering_anyone(
    store: Store, ready: WhatsApp, trouble: Trouble  # noqa: F811
) -> None:
    trouble.refused_after_send = 2
    _paid_order(store, ready)
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1)
    assert len(_logs(store, "sent")) == 2 and not _logs(store, "failed")


@pytest.mark.parametrize("arrived", [True, False])
def test_crash_during_the_send_is_shown_and_not_repeated(
    store: Store, ready: WhatsApp, trouble: Trouble, arrived: bool  # noqa: F811
) -> None:
    store.add(2)
    store.pay(store.checkout().json(), "10")
    if arrived:
        trouble.after_send = _die
    else:
        trouble.before_send = _die
    with pytest.raises(ServerDied):
        _reconcile(store, ready, "10")
    trouble.before_send = trouble.after_send = lambda _phone: None
    _everything_runs_again(store, ready)
    # O aviso da loja estava saindo na queda; o do cliente ainda nao tinha comecado
    assert _counts(ready) == (int(arrived), 0, 1)
    [doubt] = _logs(store, "failed")
    assert doubt.event_type == "sales_reservation" and doubt.error_message == IN_DOUBT


def test_crash_between_two_people_only_reaches_the_missing_one(
    store: Store, ready: WhatsApp, trouble: Trouble  # noqa: F811
) -> None:
    ready.recipient("sales_reservation", SECOND_SELLER)
    store.add(2)
    store.pay(store.checkout().json(), "10")
    trouble.before_send = lambda phone: _die(phone) if phone == CUSTOMER else None
    trouble.after_send = lambda phone: _die(phone) if phone == SALES else None
    with pytest.raises(ServerDied):
        _reconcile(store, ready, "10")
    trouble.before_send = trouble.after_send = lambda _phone: None
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and len(ready.to(SECOND_SELLER)) == 1


def test_no_answer_after_sending_is_doubt_but_no_connection_is_retried(
    store: Store, ready: WhatsApp, trouble: Trouble  # noqa: F811
) -> None:
    def lost(_phone: str) -> None:
        raise httpx.ReadTimeout("sem resposta")

    def unreachable(_phone: str) -> None:
        raise httpx.ConnectError("fora do ar")

    trouble.after_send = lost
    _paid_order(store, ready)
    trouble.after_send = lambda _phone: None
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and len(_logs(store, "failed")) == 2

    trouble.before_send = unreachable
    _paid_order(store, ready, "11")
    trouble.before_send = lambda _phone: None
    assert _counts(ready) == (1, 0, 1) and len(_logs(store, "pending_retry")) == 2
    _everything_runs_again(store, ready)
    assert _counts(ready) == (2, 0, 2) and len(_logs(store, "failed")) == 2


def test_resend_queue_does_not_repeat_the_whole_batch(
    store: Store, ready: WhatsApp, trouble: Trouble  # noqa: F811
) -> None:
    ready.online = False
    _paid_order(store, ready)
    assert not ready.sent and len(_logs(store, "pending_retry")) == 2
    ready.online = True
    trouble.refused_after_send = 3
    assert ready.retry()["sent"] == 2
    trouble.refused_after_send = 0
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and len(_logs(store, "failed")) == 2


def test_two_processes_resending_send_once(store: Store, ready: WhatsApp, monkeypatch) -> None:  # noqa: F811
    ready.online = False
    _paid_order(store, ready)
    ready.online = True
    barrier = Barrier(2)
    send_once = staff_notifications._send_once

    def together(*args):  # type: ignore[no-untyped-def]
        barrier.wait(10)  # os dois ja leram a linha como pendente
        return send_once(*args)

    monkeypatch.setattr(staff_notifications, "_send_once", together)
    with ThreadPoolExecutor(2) as pool:
        reports = list(pool.map(lambda _n: ready.retry(), range(2)))
    assert sum(report["sent"] for report in reports) == 2 and _counts(ready) == (1, 0, 1)


def test_two_processes_wake_up_the_same_saved_alert_once(store: Store, ready: WhatsApp, monkeypatch) -> None:  # noqa: F811
    ready.recipient("sales_reservation", SECOND_SELLER)
    with store.db() as db:
        db.add(
            NotificationDispatchLog(
                event_type="sales_reservation", department="vendas", recipient_name="Sem destinatário configurado",
                message="oi", provider="local_audit", status="logged_only",
            )
        )
        db.commit()
    barrier = Barrier(2)
    resolve = staff_notifications.resolve_staff_targets

    def together(*args, **kwargs):  # type: ignore[no-untyped-def]
        barrier.wait(10)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(staff_notifications, "resolve_staff_targets", together)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _n: ready.retry(), range(2)))
    ready.retry()
    assert len(ready.to(SALES)) == 1 and len(ready.to(SECOND_SELLER)) == 1


def test_clear_failure_waits_seconds_and_nothing_goes_out_unmarked(
    store: Store, ready: WhatsApp, trouble: Trouble, monkeypatch  # noqa: F811
) -> None:
    _pay_and_die(store, ready, monkeypatch)
    trouble.refuse_next = 1  # o banco recusa a gravacao que vem antes do primeiro envio
    with store.db() as db:
        first = db.execute(
            select(PendingOrderNotice.id, PendingOrderNotice.kind, PendingOrderNotice.attempts).limit(1)
        ).one()
        assert order_notice_queue.deliver_notices(db, store.settings, [first], wuzapi_transport=ready.transport) == {}
    assert not ready.sent
    with store.db() as db:
        notice = db.get(PendingOrderNotice, first.id)
        assert notice.attempts == 1
        assert as_utc(notice.next_try_at) - utc_now() <= timedelta(seconds=15)
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and not _logs(store, "failed")


def test_waits_between_clear_failures_stay_short(store: Store, ready: WhatsApp, monkeypatch) -> None:  # noqa: F811
    def broken(*_args: object) -> None:
        raise RuntimeError("texto nao montou")

    monkeypatch.setattr(order_notice_queue, "_send", broken)
    _pay_and_die(store, ready, monkeypatch)
    waits = []
    for _ in range(4):
        _sweep(store, ready)
        with store.db() as db:
            next_try = db.scalar(select(func.min(PendingOrderNotice.next_try_at)))
            waits.append(round((as_utc(next_try) - utc_now()).total_seconds(), -1))
    assert waits == [pytest.approx(expected, abs=10) for expected in (15, 60, 240, 600)]


def _refund_notices(shop: Store, whats: WhatsApp, number: str, settings: Settings | None = None) -> None:
    with shop.db() as db:
        order = db.scalar(select(Order).where(Order.order_number == number))
        refund = PaymentRefund(
            order_id=order.id, provider_payment_id="10", idempotency_key=uuid4().hex, amount=1, reason="x",
            status="approved", requested_by_user_id=db.scalar(select(User.id).where(User.role == "admin")),
        )
        db.add(refund)
        db.flush()
        notices = order_notice_queue.queue_refund(db, order, refund)
        db.commit()
        order_notice_queue.deliver_notices(db, settings or shop.settings, notices, wuzapi_transport=whats.transport)


def test_owner_is_told_once_about_a_refund(
    store: Store, ready: WhatsApp, trouble: Trouble, monkeypatch  # noqa: F811
) -> None:
    number = _paid_order(store, ready)
    ready.sent.clear()
    told: list[str] = []

    def owner(*_args: object, subject: str, **_kwargs: object) -> bool:
        told.append(subject)
        trouble.refuse_next = 3 if len(told) == 1 else 0
        return True

    monkeypatch.setattr(order_notice_queue, "notify_owner", owner)
    for _ in range(2):  # o primeiro sai e fica em duvida; o segundo sai limpo
        _refund_notices(store, ready, number)
        _everything_runs_again(store, ready)
        assert [log.event_type for log in _logs(store, "failed")] == ["refund_owner"]
    assert len(told) == 2 and len(ready.to(CUSTOMER)) == 2


def test_owner_alert_that_failed_is_retried_and_never_vanishes(
    store: Store, ready: WhatsApp, monkeypatch  # noqa: F811
) -> None:
    number = _paid_order(store, ready)
    settings = store.settings.model_copy(
        update={
            "payment_owner_email": "dono@teste.com", "smtp_host": "smtp.test", "smtp_from": "loja@teste.com",
            "payment_owner_whatsapp": OWNER,
        }
    )
    assert settings.is_owner_email_configured
    emails: list[str] = []
    down = [True]

    def send_email(*_args: object, subject: str, **_kwargs: object) -> None:
        if down[0]:
            raise ConnectionRefusedError("smtp fora do ar")
        emails.append(subject)

    monkeypatch.setattr(owner_alerts, "_send_email", send_email)

    def again() -> None:
        with store.db() as db:
            db.execute(update(PendingOrderNotice).values(next_try_at=utc_now() - timedelta(seconds=1)))
            db.commit()
            order_notice_queue.send_overdue_notices(db, settings, wuzapi_transport=ready.transport)

    _refund_notices(store, ready, number, settings)
    assert _waiting(store) == 1 and not _logs(store, "failed")
    down[0] = False
    again()
    assert len(emails) == 1 and _waiting(store) == 0 and not _logs(store, "failed")
    assert len(ready.to(OWNER)) == 1  # a copia por WhatsApp nao se repete junto com o e-mail

    down[0] = True
    _refund_notices(store, ready, number, settings)
    for _ in range(4):
        assert _waiting(store) == 1
        again()
    [lost] = _logs(store, "failed")
    assert _waiting(store) == 0 and lost.event_type == "refund_owner" and lost.reference_code == number
    assert "falhou" in (lost.error_message or "") and len(ready.to(OWNER)) == 2


def test_gateway_timeout_is_doubt(store: Store, ready: WhatsApp, trouble: Trouble) -> None:  # noqa: F811
    """O intermediario desistiu, mas o WhatsApp ja tinha mandado."""
    late = [504, 502]
    answer = trouble.whats.transport.handler

    def gateway(request: httpx.Request) -> httpx.Response:
        response = answer(request)
        if request.url.path.endswith("/send/text") and late:
            return httpx.Response(late.pop(), text="gateway timeout")
        return response

    ready.transport = store.client.app.state.wuzapi_http_transport = httpx.MockTransport(gateway)
    _paid_order(store, ready)
    _everything_runs_again(store, ready)
    assert _counts(ready) == (1, 0, 1) and {log.error_message for log in _logs(store, "failed")} == {IN_DOUBT}


def test_alert_that_never_had_a_destination_shows_up_after_a_day(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    number = _paid_order(store, whatsapp)
    login_admin_with_2fa(store.client)
    unlock_security(store.client)

    def shown() -> set[tuple[str, str, bool]]:
        items = store.client.get("/api/v1/admin/store/system-health").json()["failed_messages"]
        return {(item["reference"], item["status"], item["in_doubt"]) for item in items}

    assert shown() == set()  # ainda pode sair quando o WhatsApp ligar
    with store.db() as db:
        db.execute(update(NotificationDispatchLog).values(created_at=utc_now() - timedelta(hours=25)))
        db.commit()
    assert shown() == {(number, "logged_only", False)}


@pytest.mark.parametrize(
    ("answer", "outcome", "left"),
    [
        (None, "sent", None),
        (httpx.ReadTimeout("sem resposta"), "doubt", "failed"),
        (AttributeError("resposta estranha"), "doubt", "failed"),
        (ExternalServiceError("Evolution API retornou HTTP 504"), "doubt", "failed"),
        (ExternalServiceError("Evolution API retornou HTTP 401"), "error", "pending_retry"),
    ],
)
def test_reply_to_a_customer_goes_out_once(
    store: Store, trouble: Trouble, answer: Exception | None, outcome: str, left: str | None  # noqa: F811
) -> None:
    tries: list[str] = []

    def send(body: str) -> None:
        # A marca ja esta gravada quando a mensagem sai
        assert [log.error_message for log in _logs(store, "failed")] == [IN_DOUBT]
        tries.append(body)
        if answer is not None:
            raise answer

    with store.db() as db:
        reply = mark_reply(db, provider="evolution", recipient_phone=CUSTOMER, message="oi", event_id="E1")
        db.commit()
        assert send_reply_once(db, reply, send) == outcome
    with store.db() as db:
        assert db.scalar(select(NotificationDispatchLog.status)) == left
    assert tries == ["oi"]


def test_direct_staff_alert_follows_the_same_rule(store: Store, ready: WhatsApp, trouble: Trouble) -> None:  # noqa: F811
    trouble.refused_after_send = 3
    with store.db() as db:
        report = dispatch_staff_notification(
            department="vendas", event_type="sales_reservation", message="oi", db=db, settings=store.settings,
            wuzapi_transport=ready.transport,
        )
    assert report["wuzapi_sent_count"] == 1 and "log_id" not in report["deliveries"][0]
    trouble.refused_after_send = 0
    with store.db() as db:
        db.execute(update(NotificationDispatchLog).values(updated_at=utc_now() - timedelta(hours=1)))
        db.commit()
        retry_pending_notifications(db, settings=store.settings, wuzapi_transport=ready.transport)
    assert len(ready.to(SALES)) == 1 and _logs(store, "failed")[0].error_message == IN_DOUBT


@pytest.mark.parametrize("moment", ["before_the_send", "during_the_send", "database_refuses"])
def test_a_crash_while_calling_the_courier_never_calls_twice(
    store: Store, ready: WhatsApp, trouble: Trouble, monkeypatch, moment: str  # noqa: F811
) -> None:
    number = _paid_order(store, ready)

    def prepare() -> None:
        with store.db() as db:
            order = db.scalar(select(Order).where(Order.order_number == number))
            change_order_status(
                db, store.settings, order=order, target="preparing", actor=None, actor_channel="teste", notify=False,
                wuzapi_transport=ready.transport,
            )

    def die(*_args: object, **_kwargs: object) -> None:
        raise ServerDied

    with monkeypatch.context() as patch:
        if moment == "database_refuses":
            trouble.refused_after_send = 3
            prepare()
        else:
            if moment == "before_the_send":
                patch.setattr(courier_delivery, "send_recorded", die)
            else:
                trouble.after_send = _die
            with pytest.raises(ServerDied):
                prepare()
    trouble.after_send, trouble.refused_after_send = lambda _phone: None, 0
    assert store.orders()[number][0] == "preparing"
    # A loja clica de novo, e o processo de fundo passa varias vezes
    prepare()
    _everything_runs_again(store, ready)
    assert len(ready.to(COURIER)) == 1
    # Sem certeza da entrega, o gestor ve no painel
    assert [log.event_type for log in _logs(store, "failed")] == ([] if moment == "before_the_send" else ["courier"])
