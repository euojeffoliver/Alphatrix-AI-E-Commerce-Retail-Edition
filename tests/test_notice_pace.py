"""Avisos automaticos saem um por vez, com 20 a 40 segundos entre eles; a conversa responde na hora."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import re
from threading import Barrier

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from app.config import Settings
from app.database.base import utc_now
from app.database.models import NotificationDispatchLog, Order
from app.services import notice_pace, notice_sender, staff_notifications
from app.services.account_access import notify_account_change, send_code
from app.services.notice_sender import NoticeSender, send_next_notice
from app.services.owner_alerts import notify_owner
from app.services.staff_notifications import dispatch_staff_notification, never_went_out, notify_customer
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_paid_notice_survives_crash import _counts, _waiting, ready  # noqa: F401
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _chat, _paid_order, whatsapp  # noqa: F401

PERSON = "5511944443333"


class Line:
    """A fila com um relogio que o teste adianta."""

    def __init__(self, shop: Store, whats: WhatsApp, patch: pytest.MonkeyPatch) -> None:
        self.shop, self.whats, self.clock = shop, whats, utc_now()
        patch.setattr(notice_pace, "utc_now", lambda: self.clock)

    def look(self) -> int:
        """Uma olhada na fila. Devolve quantas mensagens sairam."""
        before = len(self.whats.sent)
        with self.shop.db() as db:
            send_next_notice(db, self.shop.settings, transport=self.whats.transport)
        return len(self.whats.sent) - before

    def run(self, seconds: int) -> list[int]:
        """Segundo a segundo, como na loja. Devolve em que segundo cada mensagem saiu."""
        times = []
        for second in range(seconds):
            sent = self.look()
            assert sent <= 1
            times += [second] * sent
            self.clock += timedelta(seconds=1)
        return times


@pytest.fixture
def line(ready: WhatsApp, monkeypatch: pytest.MonkeyPatch) -> Line:  # noqa: F811
    settings = ready.store.settings
    monkeypatch.setattr(settings, "notice_gap_min_seconds", 20.0)
    monkeypatch.setattr(settings, "notice_gap_max_seconds", 40.0)
    return Line(ready.store, ready, monkeypatch)


def _tell(line: Line, count: int, **values: str) -> None:
    with line.shop.db() as db:
        for number in range(count):
            notify_customer(
                db, line.shop.settings, phone=PERSON, name="Ana", message=f"aviso {number}",
                **({"event_type": "order_ready", "reference_code": f"R{number}"} | values),
                wuzapi_transport=line.whats.transport,
            )


def _rows(line: Line, *where: object) -> list[NotificationDispatchLog]:
    with line.shop.db() as db:
        return list(db.scalars(select(NotificationDispatchLog).where(*where).order_by(NotificationDispatchLog.id)))


def test_the_shipped_gap_is_20_to_40_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOTICE_GAP_MIN_SECONDS")
    monkeypatch.delenv("NOTICE_GAP_MAX_SECONDS")
    settings = Settings(_env_file=None)
    assert (settings.notice_gap_min_seconds, settings.notice_gap_max_seconds) == (20, 40)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, notice_gap_min_seconds=50)


def test_each_notice_waits_a_different_time(line: Line) -> None:
    _tell(line, 12)
    assert not line.whats.sent
    times = line.run(600)
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    # O relogio do teste anda de 1 em 1 segundo, entao a olhada pega o envio ate 1 s depois
    assert len(times) == 12 and all(20 <= gap <= 41 for gap in gaps)
    assert len(set(gaps)) > 3
    assert [body[-1] for body in line.whats.to(PERSON)][:3] == ["0", "1", "2"]


def test_a_paid_order_reaches_everyone_one_at_a_time(line: Line) -> None:
    _paid_order(line.shop, line.whats)
    assert not line.whats.sent and _waiting(line.shop) == 2
    assert len(line.run(130)) == 2
    assert _counts(line.whats) == (1, 0, 1) and _waiting(line.shop) == 0
    assert not line.run(120)


def test_every_kind_of_notice_waits_and_the_chat_does_not(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, transport = line.shop.settings, line.whats.transport
    monkeypatch.setattr(settings, "payment_owner_whatsapp", "5511900000000")
    for sector in ("exchange", "delivery_manager", "human_handoff"):
        line.whats.recipient(sector, SALES)
    with line.shop.db() as db:
        for event in ("exchange", "receiving_delivery", "human_handoff", "reservation", "courier", "low_stock"):
            dispatch_staff_notification(
                department="x", event_type=event, message=event, db=db, settings=settings, wuzapi_transport=transport
            )
        notify_owner(db, settings, subject="Alerta", body="Texto", wuzapi_transport=transport)
        notify_account_change(
            db, settings, email="a@example.com", phone=PERSON, what="Senha trocada.", transport=transport
        )
        assert not line.whats.sent
        # Quem pediu o codigo esta com a tela aberta esperando
        assert send_code(db, settings, phone=PERSON, code="123456", transport=transport)
    assert len(line.whats.sent) == 1
    assert _chat(line.shop, "Qual o horário de funcionamento?", "conversa-1").response
    assert len(line.run(400)) == 8


def test_no_one_sends_around_the_line() -> None:
    """Envio novo no codigo precisa passar pela fila ou entrar aqui, com o motivo."""
    direct = {
        "app/routes/whatsapp_cloud.py",  # teste pedido na tela
        "app/routes/integrations.py",  # teste pedido na tela
        "app/services/inbound_message_queue.py",  # conversa
        "app/services/account_access.py",  # codigo de acesso
        "app/services/staff_notifications.py",  # a propria fila
        "app/services/whatsapp_cloud_service.py",  # o canal
        "app/services/wuzapi_service.py",  # o canal
        # Conferem `is_paced` antes; provado em test_every_kind_of_notice_waits e nos testes abaixo
        "app/services/owner_alerts.py",
        "app/services/ai_product_pipeline.py",
        "app/services/operations/reservations.py",
    }
    root = Path(__file__).parent.parent
    found = {
        path.relative_to(root).as_posix()
        for path in (root / "app").rglob("*.py")
        if "core/channels" not in path.as_posix() and re.search(r"\.send_(text|media)\w*\(", path.read_text("utf-8"))
    }
    assert found <= direct
    for name in ("owner_alerts", "ai_product_pipeline", "operations/reservations"):
        assert "is_paced(" in (root / f"app/services/{name}.py").read_text("utf-8")


def test_two_processes_send_only_one(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    _tell(line, 4)
    barrier = Barrier(2)
    take = notice_pace.take_slot

    def together(*args: object) -> bool:
        barrier.wait(10)
        return take(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(notice_sender.pace, "take_slot", together)

    def look(_n: int) -> None:
        with line.shop.db() as db:
            send_next_notice(db, line.shop.settings, transport=line.whats.transport)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(look, range(2)))
    assert len(line.whats.sent) == 1


def test_urgent_goes_first_and_marketing_last(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notice_sender, "is_friendly_hour", lambda: True)
    _tell(line, 1, event_type="abandoned_cart")
    number = _paid_order(line.shop, line.whats)
    _tell(line, 1, event_type="human_handoff")
    assert len(line.run(250)) == 4
    kinds = [row.event_type for row in _rows(line, NotificationDispatchLog.status == "sent")]
    assert len(kinds) == 4
    bodies = [body for _phone, body in line.whats.sent]
    assert "aviso 0" in bodies[0] and "aviso 0" in bodies[-1] and all(number in body for body in bodies[1:3])


def test_marketing_never_leaves_at_night(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notice_sender, "is_friendly_hour", lambda: False)
    _tell(line, 1, event_type="repurchase")
    assert not line.run(60)


def test_customer_is_not_told_of_an_order_cancelled_in_line(line: Line) -> None:
    number = _paid_order(line.shop, line.whats)
    # O primeiro sai; os outros ainda esperam quando o pedido e cancelado
    assert line.look() == 1
    with line.shop.db() as db:
        db.execute(update(Order).where(Order.order_number == number).values(status="cancelled"))
        db.commit()
    line.run(150)
    assert not line.whats.to(CUSTOMER)


def test_courier_is_not_called_for_an_order_cancelled_in_line(line: Line) -> None:
    number = _paid_order(line.shop, line.whats)
    line.run(150)
    login_admin_with_2fa(line.shop.client)
    url = f"/api/v1/admin/orders/{number}/status"
    chosen = line.shop.client.patch(url, json={"status": "preparing"}).json()
    assert chosen["courier_notify"] == "queued" and not line.whats.to(COURIER)
    assert line.shop.client.patch(url, json={"status": "cancelled"}).status_code == 200
    line.run(200)
    # Quem nem foi chamado tambem nao recebe o cancelamento
    assert not line.whats.to(COURIER)


def test_a_reminder_already_in_line_is_dropped_when_it_no_longer_helps(line: Line) -> None:
    number = _paid_order(line.shop, line.whats)
    _tell(line, 1, event_type="order_pay_reminder", reference_code=number)
    _tell(line, 1, event_type="courier", reference_code=number)
    with line.shop.db() as db:
        db.execute(update(Order).where(Order.order_number == number).values(status="delivered"))
        db.commit()
    line.run(200)
    assert not line.whats.to(PERSON)
    dropped = _rows(line, NotificationDispatchLog.error_message.is_not(None))
    assert {row.status for row in dropped} == {"logged_only"} and len(dropped) == 2
    # Nao e falha: nao pode assustar o gestor
    assert not _rows(line, never_went_out())


def test_waiting_is_not_shown_as_a_failure(line: Line) -> None:
    _tell(line, 3)
    assert not _rows(line, never_went_out())
    with line.shop.db() as db:
        assert notice_pace.line_summary(db, line.shop.settings) == {"waiting": 3, "minutes": 2, "until_opening": 0}


def test_disconnected_whatsapp_keeps_the_line_and_returns_with_the_gap(
    line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(staff_notifications, "is_due", lambda *_args: True)
    monkeypatch.setattr(notice_sender, "is_due", lambda *_args: True)
    line.whats.online = False
    _tell(line, 3)
    assert not line.run(200)
    assert len(_rows(line, NotificationDispatchLog.status == "pending_retry")) == 3
    line.whats.online = True
    times = line.run(200)
    assert len(times) == 3 and all(b - a >= 20 for a, b in zip(times, times[1:]))


def test_the_panel_button_puts_failures_back_in_line_without_a_burst(line: Line) -> None:
    line.whats.online = False
    _tell(line, 3)
    line.run(90)
    line.whats.online = True
    assert line.whats.retry()["queued"] == 3 and not line.whats.sent
    assert len(line.run(150)) == 3


def test_a_clock_that_goes_back_does_not_stop_the_line(line: Line) -> None:
    _tell(line, 2)
    assert line.look() == 1
    line.clock -= timedelta(hours=5)
    assert line.look() == 1


def test_the_background_thread_sends_and_survives_an_error(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notice_sender, "_IDLE_SECONDS", 0.01)
    monkeypatch.setattr(notice_sender, "_ERROR_SECONDS", 0.01)
    calls: list[datetime] = []

    def send(db: object, settings: Settings) -> float:
        calls.append(datetime.now())
        if len(calls) == 1:
            raise RuntimeError("banco fora")
        return 0.01

    monkeypatch.setattr(notice_sender, "send_next_notice", send)
    sender = NoticeSender(line.shop.db, line.shop.settings)
    sender.start()
    deadline = datetime.now() + timedelta(seconds=5)
    while len(calls) < 3 and datetime.now() < deadline:
        pass
    sender.stop()
    assert len(calls) >= 3 and not sender._thread.is_alive()
