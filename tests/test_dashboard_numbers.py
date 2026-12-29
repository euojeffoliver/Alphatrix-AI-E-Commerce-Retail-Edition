"""Numeros da tela inicial: cada pessoa conta uma vez, no periodo, e a conversao liga a conversa a compra."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.database.models import (
    Conversation, Message, Order, OrderItem, Product, ProductReview, Reservation, User,
)
from app.services.analytics_service import build_admin_analytics
from tests.test_cart_survives_payment import Store, store  # noqa: F401

NOW = datetime.now(timezone.utc)


class Shop:
    def __init__(self, db: Any) -> None:
        self.db = db
        self.count = 0

    def _add(self, row: Any) -> Any:
        self.count += 1
        self.db.add(row)
        self.db.flush()
        return row

    def user(self, *, phone: str | None = None, role: str = "customer") -> int:
        email = f"pessoa{self.count}@teste.local"
        return self._add(User(email=email, full_name="Pessoa", password_hash="x", role=role, phone=phone)).id

    def talk(self, session: str, channel: str, *, user: int | None = None, ago: int = 2, sender: str = "user") -> None:
        row = self._add(Conversation(session_id=session, channel=channel, user_id=user))
        when = NOW - timedelta(minutes=ago)
        self._add(Message(conversation_id=row.id, sender=sender, content="oi", created_at=when))

    def buy(self, user: int, *, total: str = "100", ago: int = 1, paid: bool = True, status: str = "confirmed") -> Order:
        order = self._add(Order(
            order_number=f"N-{self.count}", user_id=user, status=status,
            payment_status="paid" if paid else "pending",
            shipping_address="Rua A, 1", payment_method="mercadopago_checkout", subtotal=Decimal(total),
            shipping_fee=0, total_amount=Decimal(total), created_at=NOW - timedelta(minutes=ago),
        ))
        product = self.db.get(Product, 1)
        self._add(OrderItem(order_id=order.id, product_id=1, product_name=product.name, product_sku=product.sku,
                            quantity=1, unit_price=Decimal(total), line_total=Decimal(total)))
        return order

    def reserve(self, session: str, *, order: Order | None = None, status: str = "active") -> None:
        self._add(Reservation(
            reservation_code=f"R-{self.count}", product_id=1, session_id=session, quantity=1, customer_name="Ana",
            status="converted" if order else status, order_id=order.id if order else None,
        ))

    def numbers(self, channel: str = "all", period: str = "today") -> dict[str, Any]:
        self.db.commit()
        return build_admin_analytics(self.db, period=period, channel=channel)


@pytest.fixture()
def shop(store: Store):  # noqa: F811
    with store.db() as db:
        yield Shop(db)


@pytest.fixture(autouse=True)
def away_from_midnight() -> None:
    """Perto da virada do dia de Brasilia, "ha 5 minutos" seria ontem."""
    local = NOW - timedelta(hours=3)
    if local.hour == 0 and local.minute < 15:
        pytest.skip("Virada do dia em Brasilia.")


def test_nobody_talked_means_no_conversion_instead_of_a_percentage(shop: Shop) -> None:
    kpis = shop.numbers()["kpis"]
    assert (kpis["customers"], kpis["conversion_rate"], kpis["reviews"]) == (0, None, {"count": 0, "average": None})
    shop.buy(shop.user())
    kpis = shop.numbers()["kpis"]
    # Antes: uma venda sem conversa virava 100% de conversao e 100% de satisfacao
    assert (kpis["customers"], kpis["customers_only_bought"], kpis["conversion_rate"]) == (1, 1, None)
    assert "satisfaction_rate" not in kpis


def test_each_person_counts_once_and_the_groups_add_up(shop: Shop) -> None:
    both = shop.user(phone="11988887777")
    shop.talk("site-1", "web_whatsapp_sim", user=both)
    shop.talk("wuzapi_5511988887777", "whatsapp_wuzapi")
    shop.buy(both)
    shop.buy(both)
    shop.talk("site-2", "web_whatsapp_sim")
    shop.talk("meta_5511900001111", "whatsapp_meta")
    shop.buy(shop.user())
    kpis = shop.numbers()["kpis"]
    # Quem falou nos dois lugares entra em WhatsApp, e so ali
    assert (kpis["customers_whatsapp"], kpis["customers_site"], kpis["customers_only_bought"]) == (2, 1, 1)
    assert kpis["customers"] == 4 and kpis["orders"] == 3
    assert (kpis["talked"], kpis["bought_after_talking"], kpis["conversion_rate"]) == (3, 1, 33.3)


def test_the_site_chat_is_not_whatsapp(shop: Shop) -> None:
    shop.talk("site-1", "web_whatsapp_sim")
    assert shop.numbers("whatsapp")["kpis"]["customers"] == 0
    assert shop.numbers("store")["kpis"]["customers"] == 1


def test_only_what_happened_in_the_period_and_by_customers_counts(shop: Shop) -> None:
    shop.talk("antiga", "whatsapp_wuzapi", ago=60 * 24 * 10)
    shop.talk("so-a-ia-falou", "whatsapp_wuzapi", sender="agent")
    shop.talk("dono-testando", "web_whatsapp_sim", user=shop.user(role="admin"))
    shop.talk("equipe-testando", "web_whatsapp_sim", user=shop.user(role="staff"))
    assert shop.numbers()["kpis"]["customers"] == 0
    assert shop.numbers(period="30d")["kpis"]["customers"] == 1


def test_buying_before_talking_is_not_conversion(shop: Shop) -> None:
    user = shop.user()
    shop.buy(user, ago=5)
    shop.talk("depois", "web_whatsapp_sim", user=user, ago=2)
    kpis = shop.numbers()["kpis"]
    assert (kpis["customers"], kpis["talked"], kpis["conversion_rate"]) == (1, 1, 0.0)


@pytest.mark.parametrize("session, phone", [("wuzapi_551188887777", "(11) 98888-7777"), ("meta_5511988887777", "5511988887777")])
def test_whatsapp_talk_finds_the_purchase_made_on_the_site_by_phone(shop: Shop, session: str, phone: str) -> None:
    shop.talk(session, "whatsapp_wuzapi")
    shop.buy(shop.user(phone=phone))
    data = shop.numbers()
    assert data["kpis"]["conversion_rate"] == 100.0 and data["kpis"]["customers"] == 1
    # A venda continua sendo da loja online; a conversa e que foi do WhatsApp
    assert [channel["orders"] for channel in data["channels"]] == [0, 1]
    assert shop.numbers("whatsapp")["kpis"]["bought_after_talking"] == 1


def test_reservation_only_becomes_a_sale_when_paid_and_keeps_its_channel(shop: Shop) -> None:
    shop.talk("wuzapi_5511911112222", "whatsapp_wuzapi")
    shop.talk("site-9", "web_whatsapp_sim")
    shop.reserve("site-9")
    shop.reserve("wuzapi_5511911112222", status="expired")
    waiting = shop.numbers()
    assert waiting["kpis"]["orders"] == 0 and waiting["kpis"]["bought_after_talking"] == 0
    assert {(e["status_label"], e["channel"], e["customer_name"]) for e in waiting["recent_orders"]} == {
        ("Reservado", "store", "Ana"), ("Reserva vencida", "whatsapp", "Ana"),
    }

    shop.reserve("wuzapi_5511911112222", order=shop.buy(shop.user(), total="80"))
    shop.buy(shop.user(), total="20")
    data = shop.numbers()
    assert [(c["share"], c["revenue"], c["orders"]) for c in data["channels"]] == [(80, 80.0, 1), (20, 20.0, 1)]
    assert data["kpis"]["bought_after_talking"] == 1
    whatsapp = shop.numbers("whatsapp")
    assert (whatsapp["kpis"]["revenue"], whatsapp["kpis"]["orders"]) == (80.0, 1)
    assert whatsapp["top_products"][0]["units_sold"] == 1 and whatsapp["categories"][0]["revenue"] == 80.0
    assert shop.numbers("store")["kpis"]["revenue"] == 20.0
    # A reserva paga aparece uma vez so, como pedido
    assert len(data["recent_orders"]) == 4


def test_unpaid_order_does_not_convert(shop: Shop) -> None:
    user = shop.user()
    shop.talk("site-3", "web_whatsapp_sim", user=user, ago=5)
    shop.buy(user, paid=False)
    assert shop.numbers()["kpis"]["conversion_rate"] == 0.0


def test_rating_is_what_customers_gave_even_when_the_store_refuses_it(shop: Shop) -> None:
    for rating, status in ((5, "approved"), (4, "pending"), (1, "rejected")):
        user = shop.user()
        shop._add(ProductReview(product_id=1, user_id=user, order_id=shop.buy(user).id, rating=rating, status=status))
    assert shop.numbers()["kpis"]["reviews"] == {"count": 3, "average": 3.3}
    assert shop.numbers("whatsapp")["kpis"]["reviews"]["count"] == 0


def test_new_message_shows_without_waiting_for_the_cache(shop: Shop) -> None:
    assert shop.numbers()["kpis"]["customers"] == 0
    shop.talk("site-4", "web_whatsapp_sim")
    assert shop.numbers()["kpis"]["customers"] == 1


@pytest.mark.parametrize("period", ["today", "7d", "30d", "90d", "all"])
def test_customers_line_follows_the_period(shop: Shop, period: str) -> None:
    user = shop.user()
    shop.talk("site-5", "web_whatsapp_sim", user=user)
    shop.buy(user)
    data = shop.numbers(period=period)
    assert len(data["sparklines"]["customers"]) == len(data["series"])
    assert sum(data["sparklines"]["customers"]) == 1


@pytest.mark.parametrize("status, key, label", [
    ("preparing", "packing", "Em preparação"), ("shipped", "shipped", "Saiu para entrega"),
    ("delivered", "delivered", "Entregue"), ("confirmed", "approved", "Confirmado"),
])
def test_recent_sales_use_the_order_step_names(shop: Shop, status: str, key: str, label: str) -> None:
    shop.buy(shop.user(), status=status)
    entry = shop.numbers()["recent_orders"][0]
    assert (entry["status_key"], entry["status_label"]) == (key, label)
