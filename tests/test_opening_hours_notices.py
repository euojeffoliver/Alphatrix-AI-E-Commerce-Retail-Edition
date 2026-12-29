"""Loja fechada: o cliente e avisado na hora, e a equipe recebe um resumo quando a loja abre."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from threading import Barrier

import pytest
from sqlalchemy import select

from app.database.models import NotificationDispatchLog, NotificationRecipient, Order
from app.exceptions import DomainValidationError
from app.services import opening_hours, opening_summary, order_messages, pickup_deadline_service, store_config_service
from app.services.opening_hours import is_open as real_is_open, next_open_day as real_next_open_day
from app.services.opening_summary import send_opening_summaries
from app.services.operations.handoffs import create_human_handoff_logic
from app.services.order_messages import add_business_days
from app.services.staff_notifications import dispatch_staff_notification, notify_customer
from app.services.store_config_service import update_store_settings
from app.timezone_utils import (
    BRASILIA_TZ,
    describe_opening,
    format_brasilia_clock_context,
    is_open_at,
    next_opening,
    validate_store_visit_schedule_brasilia,
)
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_notice_pace import Line, line  # noqa: F401
from tests.test_paid_notice_survives_crash import ready  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401

HOURS = {"mon_fri": "07h às 18h", "saturday": "08h às 12h", "sunday": "Fechado"}
SATURDAY_NIGHT = datetime(2027, 3, 6, 22, 10, tzinfo=BRASILIA_TZ)
SUNDAY = datetime(2027, 3, 7, 10, 0, tzinfo=BRASILIA_TZ)
MONDAY_EARLY = datetime(2027, 3, 8, 6, 59, tzinfo=BRASILIA_TZ)
MONDAY_OPEN = datetime(2027, 3, 8, 7, 0, tzinfo=BRASILIA_TZ)


class Shop:
    def __init__(self, whats: WhatsApp, patch: pytest.MonkeyPatch) -> None:
        self.whats, self.store, self.patch = whats, whats.store, patch
        patch.setattr(opening_hours, "is_open", real_is_open)
        patch.setattr(opening_hours, "next_open_day", real_next_open_day)
        self.at(SATURDAY_NIGHT)
        self.hours(**HOURS, delivery_days="2")

    def at(self, now: datetime) -> None:
        for module in (opening_hours, order_messages, pickup_deadline_service, store_config_service):
            self.patch.setattr(module, "now_brasilia", lambda: now)

    def hours(self, **values: object) -> None:
        with self.store.db() as db:
            update_store_settings(db, payload={"business_hours": values}, settings=self.store.settings)

    def look(self) -> None:
        """Uma volta do processo de fundo."""
        with self.store.db() as db:
            send_opening_summaries(db, self.store.settings, wuzapi_transport=self.whats.transport)
        self.whats.retry()

    def tell(self, event_type: str, message: str, code: str) -> None:
        with self.store.db() as db:
            dispatch_staff_notification(
                department="loja", event_type=event_type, message=message, reference_code=code,
                db=db, settings=self.store.settings, wuzapi_transport=self.whats.transport,
            )


@pytest.fixture
def shop(ready: WhatsApp, monkeypatch: pytest.MonkeyPatch) -> Shop:  # noqa: F811
    return Shop(ready, monkeypatch)


def _pickup(shop: Shop) -> str:
    shop.store.add(1)
    done = shop.store.checkout(fulfillment_mode="store_pickup", payment_method="pickup_pix", shipping_address=None)
    assert done.status_code == 201, done.text
    return done.json()["order_number"]


def test_customer_hears_at_once_and_the_team_only_when_it_opens(shop: Shop) -> None:
    number = _paid_order(shop.store, shop.whats)
    [message] = shop.whats.to(CUSTOMER)
    assert "A loja está fechada agora e começa a preparar na segunda-feira, 08/03, a partir das 07h." in message
    # Dois dias uteis contados da segunda em que a loja abre, e nao do sabado
    assert "Prazo: até 10/03/2027" in message and number in message
    for moment in (SATURDAY_NIGHT, SUNDAY, MONDAY_EARLY):
        shop.at(moment)
        shop.look()
        assert not shop.whats.to(SALES) and not shop.whats.to(COURIER)

    shop.at(MONDAY_OPEN)
    shop.look()
    shop.look()
    [sales] = shop.whats.to(SALES)
    assert "Enquanto a loja estava fechada: 1 venda." in sales and number in sales and "já pago" in sales
    assert "Confira no painel" in sales
    # O entregador so e chamado quando a loja comeca a preparar
    assert "só é avisado quando você marcar" in sales and not shop.whats.to(COURIER)
    login_admin_with_2fa(shop.store.client)
    shop.store.client.patch(f"/api/v1/admin/orders/{number}/status", json={"status": "preparing"})
    [courier] = shop.whats.to(COURIER)
    assert "Local de Entrega:" in courier and "Prazo: até 10/03/2027" in courier and "R$" not in courier


def test_several_sales_become_one_message_with_product_and_time(shop: Shop) -> None:
    numbers = [_pickup(shop), _pickup(shop), _paid_order(shop.store, shop.whats)]
    shop.tell("exchange", "Protocolo: TRC-1", "TRC-1")
    with shop.store.db() as db:
        db.add(NotificationRecipient(event_type="exchange", recipient_name="Equipe", whatsapp_phone=SALES))
        db.commit()
    shop.at(MONDAY_OPEN)
    shop.look()
    [summary] = shop.whats.to(SALES)
    assert "Enquanto a loja estava fechada: 3 vendas, 1 troca." in summary
    assert all(number in summary for number in numbers) and "Protocolo: TRC-1" in summary
    assert summary.count("Venda em ") == 3 and summary.count("Itens: ") == 3


def test_paying_at_the_counter_also_gets_a_confirmation_with_the_address(shop: Shop) -> None:
    with shop.store.db() as db:
        update_store_settings(db, payload={"address": "Rua das Flores, 10"}, settings=shop.store.settings)
    number = _pickup(shop)
    [message] = shop.whats.to(CUSTOMER)
    for part in (
        "começa a preparar na segunda-feira", "Pedido: Confirmado, retirada na loja", number,
        "Pagamento: PIX na retirada", "Retirar em: Rua das Flores, 10", "Retirar até:",
        "Aguarde o aviso de que está pronto",
    ):
        assert part in message
    shop.at(MONDAY_OPEN)
    _pickup(shop)
    assert "já vamos preparar" in shop.whats.to(CUSTOMER)[-1] and "fechada" not in shop.whats.to(CUSTOMER)[-1]
    assert shop.whats.to(SALES)


def test_new_hours_in_the_panel_apply_to_what_is_waiting(shop: Shop) -> None:
    _pickup(shop)
    shop.look()
    assert not shop.whats.to(SALES)
    shop.hours(saturday="08h às 23h")
    shop.look()
    assert len(shop.whats.to(SALES)) == 1


def test_a_closed_day_holds_the_notices_and_the_deadline(shop: Shop) -> None:
    shop.hours(closed_dates=["2027-03-08", "2026-01-01"])
    _paid_order(shop.store, shop.whats)
    [message] = shop.whats.to(CUSTOMER)
    assert "na terça-feira, 09/03" in message and "Prazo: até 11/03/2027" in message
    shop.at(MONDAY_OPEN)
    shop.look()
    assert not shop.whats.to(SALES)
    with shop.store.db() as db:
        saved = store_config_service.get_store_settings_snapshot(db, settings=shop.store.settings)["business_hours"]
        assert saved["closed_dates"] == ["2027-03-08"]
        with pytest.raises(DomainValidationError):
            update_store_settings(
                db, payload={"business_hours": {"closed_dates": ["natal"]}}, settings=shop.store.settings
            )


def test_what_was_solved_overnight_is_left_out(shop: Shop) -> None:
    cancelled, kept = _pickup(shop), _pickup(shop)
    with shop.store.db() as db:
        db.scalar(select(Order).where(Order.order_number == cancelled)).status = "cancelled"
        db.commit()
    shop.at(MONDAY_OPEN)
    shop.look()
    [summary] = shop.whats.to(SALES)
    assert "1 venda." in summary and kept in summary and cancelled not in summary


def test_the_pickup_deadline_never_ends_on_a_closed_day(shop: Shop) -> None:
    def deadline() -> date:
        with shop.store.db() as db:
            return pickup_deadline_service.pickup_deadline_from_today(db)

    # Sabado a noite: tres dias contados da segunda em que a loja abre
    assert deadline() == date(2027, 3, 11)
    # Quinta de manha: tres dias depois e domingo, entao vale a segunda
    shop.at(datetime(2027, 3, 4, 10, 0, tzinfo=BRASILIA_TZ))
    assert deadline() == date(2027, 3, 8)
    shop.hours(closed_dates=["2027-03-08"])
    assert deadline() == date(2027, 3, 9)


def test_whoever_is_paused_at_opening_receives_nothing(shop: Shop) -> None:
    _pickup(shop)
    with shop.store.db() as db:
        person = db.scalar(select(NotificationRecipient).where(NotificationRecipient.event_type == "sales_reservation"))
        person.is_active = False
        db.commit()
    shop.at(MONDAY_OPEN)
    shop.look()
    assert not shop.whats.to(SALES)
    with shop.store.db() as db:
        [row] = db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.status == "logged_only"))
        assert row.recipient_name == "Sem destinatário configurado"


def test_a_long_summary_is_split_and_loses_nothing(shop: Shop) -> None:
    for number in range(8):
        shop.tell("sales_reservation", f"Aviso {number}: " + "x" * 900, f"R-{number}")
    shop.at(MONDAY_OPEN)
    shop.look()
    parts = shop.whats.to(SALES)
    assert 1 < len(parts) < 8 and all(len(part) < 4096 for part in parts)
    assert all(f"Aviso {number}:" in "".join(parts) for number in range(8))


def test_two_processes_send_one_summary(shop: Shop) -> None:
    _pickup(shop)
    shop.at(MONDAY_OPEN)
    together, build = Barrier(2, timeout=10), opening_summary.build_whatsapp_sender

    def at_the_same_time(*args: object, **values: object) -> object:
        together.wait()
        return build(*args, **values)

    def run(_: int) -> int:
        with shop.store.db() as db:
            try:
                return send_opening_summaries(db, shop.store.settings, wuzapi_transport=shop.whats.transport)
            except Exception:
                # Banco ocupado: este processo tenta de novo na proxima volta
                db.rollback()
                return 0

    shop.patch.setattr(opening_summary, "build_whatsapp_sender", at_the_same_time)
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2))) == [0, 1]
    shop.whats.retry()
    assert len(shop.whats.to(SALES)) == 1


def test_with_the_gap_on_customers_do_not_wait_behind_the_team(line: Line, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    shop = Shop(line.whats, monkeypatch)
    _pickup(shop)
    with shop.store.db() as db:
        notify_customer(
            db, shop.store.settings, phone=CUSTOMER, name="Ana", event_type="order_ready", reference_code="R",
            message="pronto", wuzapi_transport=shop.whats.transport,
        )
    line.run(200)
    assert len(shop.whats.to(CUSTOMER)) == 2 and not shop.whats.to(SALES)
    shop.at(MONDAY_OPEN)
    with shop.store.db() as db:
        send_opening_summaries(db, shop.store.settings, wuzapi_transport=shop.whats.transport)
    # Fechou antes de sair: espera a proxima abertura
    shop.at(SATURDAY_NIGHT)
    line.run(100)
    assert not shop.whats.to(SALES)
    shop.at(MONDAY_OPEN)
    line.run(100)
    assert len(shop.whats.to(SALES)) == 1


def test_sector_test_from_the_panel_leaves_at_any_time(shop: Shop) -> None:
    shop.tell("sales_reservation", "TESTE DE SETOR", "TEST-SETOR")
    assert len(shop.whats.to(SALES)) == 1


def test_handoff_waits_and_drops_when_someone_took_it(shop: Shop) -> None:
    shop.whats.recipient("human_handoff", SALES)
    with shop.store.db() as db:
        done = create_human_handoff_logic(
            db, reason="Quer falar com alguém", context_summary="-", dispatch_whatsapp=True,
            settings=shop.store.settings, wuzapi_transport=shop.whats.transport,
        )
    assert done["staff_notification"]["deliveries"][0]["status"] == "queued" and not shop.whats.sent
    shop.at(MONDAY_OPEN)
    shop.look()
    assert "1 cliente esperando atendente." in shop.whats.to(SALES)[0]


def test_a_store_that_never_opens_does_not_lose_notices(shop: Shop) -> None:
    shop.hours(mon_fri="Fechado", saturday="Fechado", sunday="Fechado")
    _pickup(shop)
    assert len(shop.whats.to(SALES)) == 1
    assert "Recebemos seu pedido.\n" in shop.whats.to(CUSTOMER)[0]


@pytest.mark.parametrize(
    ("now", "text"),
    [
        (datetime(2027, 3, 9, 5, 0, tzinfo=BRASILIA_TZ), "hoje, a partir das 07h"),
        (datetime(2027, 3, 9, 18, 0, tzinfo=BRASILIA_TZ), "amanhã, a partir das 07h"),
        (datetime(2027, 3, 12, 18, 0, tzinfo=BRASILIA_TZ), "amanhã, a partir das 08h"),
        (SATURDAY_NIGHT, "na segunda-feira, 08/03, a partir das 07h"),
    ],
)
def test_next_opening_is_said_as_a_person_would(now: datetime, text: str) -> None:
    opening = next_opening(now, HOURS)
    assert opening is not None and describe_opening(opening, now) == text


def test_the_doors_open_and_close_on_the_minute() -> None:
    assert not is_open_at(MONDAY_EARLY, HOURS) and is_open_at(MONDAY_OPEN, HOURS)
    assert not is_open_at(MONDAY_OPEN.replace(hour=18), HOURS)


def test_the_ai_knows_about_the_closed_day() -> None:
    hours = {**HOURS, "closed_dates": ["2027-03-08"]}
    clock = format_brasilia_clock_context(MONDAY_OPEN.replace(hour=10), hours=hours)
    assert "loja fechada no momento" in clock and "abre amanhã, a partir das 07h" in clock
    allowed, reason = validate_store_visit_schedule_brasilia("08/03/2027 às 10h", hours=hours)
    assert not allowed and "08/03" in reason
    assert add_business_days(date(2027, 3, 5), 1, frozenset({date(2027, 3, 8)})) == date(2027, 3, 9)
