"""Estorno visivel nos Pedidos e conta do relatorio: vendido - estornado = liquido, sem descontar duas vezes."""

from __future__ import annotations

from datetime import timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re
from typing import Any

import pytest
from sqlalchemy import select

from app.database.models import Order, PaymentRefund, User
from app.services.analytics_service import build_admin_analytics
from app.services.order_admin_service import REFUND_LABELS, list_orders, sales_report
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import TEST_CUSTOMER_EMAIL, login_admin_with_2fa
from tests.test_admin_orders import Refunds, fresh_code, paid_order, refund, refunds, set_status  # noqa: F401
from tests.test_cart_survives_payment import Store, store  # noqa: F401

FRONTEND = Path("app/frontend")

# numero: (situacao, pagamento, estornos do pedido de R$ 100, situacao do estorno esperada)
CASES: dict[str, tuple[str, str, list[tuple[str, str]], str | None]] = {
    "A-NORMAL": ("confirmed", "paid", [], None),
    "A-RECUSADO-NO-MP": ("confirmed", "paid", [("failed", "100")], None),
    "A-TOTAL": ("cancelled", "refunded", [("approved", "100")], "refunded"),
    "A-TOTAL-ENTREGUE": ("delivered", "refunded", [("approved", "40"), ("approved", "60")], "refunded"),
    "A-TOTAL-FEITO-NO-MP": ("cancelled", "refunded", [], "refunded"),
    "A-TOTAL-COM-RESTO": ("cancelled", "refunded", [("processing", "100")], "refunded"),
    "A-PARTE": ("delivered", "paid", [("approved", "30")], "partly_refunded"),
    "A-ANDAMENTO": ("delivered", "paid", [("processing", "100")], "refund_processing"),
    "A-PARTE-E-ANDAMENTO": ("delivered", "paid", [("approved", "30"), ("processing", "20")], "refund_processing"),
    "A-CANCELADO-ANDAMENTO": ("cancelled", "paid", [("processing", "100")], "refund_processing"),
    "A-FALTA": ("cancelled", "paid", [], "refund_due"),
    "A-FALTA-O-RESTO": ("cancelled", "paid", [("approved", "30")], "refund_due"),
    "A-CANCELADO-SEM-PAGAR": ("cancelled", "failed", [], None),
    "A-RETIRADA-CANCELADA": ("cancelled", "pay_on_pickup", [], None),
    "A-SIMULADO-CANCELADO": ("cancelled", "simulated_paid", [], None),
}


def add_order(db: Any, number: str, status: str, payment: str, refunds_: list[tuple[str, str]], total: str = "100") -> None:
    user_id = db.scalar(select(User.id).where(User.email == TEST_CUSTOMER_EMAIL))
    order = Order(
        order_number=number, user_id=user_id, status=status, payment_status=payment, shipping_address="Rua A, 1",
        payment_method="mercadopago_checkout", subtotal=Decimal(total), shipping_fee=0, total_amount=Decimal(total),
    )
    db.add(order)
    db.flush()
    for index, (state, amount) in enumerate(refunds_):
        db.add(PaymentRefund(order_id=order.id, provider_payment_id="1", idempotency_key=f"{number}-{index}",
                             amount=Decimal(amount), reason="Teste", status=state))


@pytest.fixture()
def cases(store: Store) -> Store:  # noqa: F811
    with store.db() as db:
        for number, (status, payment, rows, _) in CASES.items():
            add_order(db, number, status, payment, rows)
        db.commit()
    return store


def test_label_and_filter_follow_the_same_rule(cases: Store) -> None:
    login_admin_with_2fa(cases.client)
    seen = {o["order_number"]: o for o in cases.client.get("/api/v1/admin/orders").json()["items"]}
    assert {n: o["refund_state"] for n, o in seen.items()} == {n: case[3] for n, case in CASES.items()}
    for state, label in REFUND_LABELS.items():
        data = cases.client.get("/api/v1/admin/orders", params={"status": state}).json()
        expected = {n for n, case in CASES.items() if case[3] == state}
        assert {o["order_number"] for o in data["items"]} == expected
        assert {o["refund_label"] for o in data["items"]} == {label}
        assert data["total"] == len(expected)
        # O pedido aberto mostra a mesma etiqueta da lista
        detail = cases.client.get(f"/api/v1/admin/orders/{min(expected)}").json()
        assert (detail["refund_state"], detail["refund_label"]) == (state, label)


def test_filter_pages_and_counts_in_the_database(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        for index in range(45):
            add_order(db, f"R-{index:02d}", "cancelled", "refunded", [("approved", "100")])
            add_order(db, f"N-{index:02d}", "confirmed", "paid", [])
        db.commit()
        pages = [list_orders(db, status="refunded", page=page) for page in (1, 2, 3)]
        searched = list_orders(db, status="refunded", search="R-0")
        nothing = list_orders(db, status="refund_due")
    assert [len(p["items"]) for p in pages] == [20, 20, 5]
    assert [p["has_more"] for p in pages] == [True, True, False]
    assert {p["total"] for p in pages} == {45}
    assert len({o["order_number"] for p in pages for o in p["items"]}) == 45
    assert searched["total"] == 10
    assert (nothing["items"], nothing["total"], nothing["has_more"]) == ([], 0, False)


def test_full_page_has_no_empty_next_page(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        for index in range(20):
            add_order(db, f"R-{index:02d}", "cancelled", "refunded", [])
        db.commit()
        assert list_orders(db, status="refunded")["has_more"] is False


def test_real_flow_goes_from_due_to_refunded(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    number, total = order["order_number"], Decimal(order["total_amount"])

    def state() -> str | None:
        return store.client.get(f"/api/v1/admin/orders/{number}").json()["refund_state"]

    def report() -> tuple[float, float, float, float]:
        data = store.client.get("/api/v1/admin/orders-report").json()
        return data["revenue"], data["refunded"], data["net_revenue"], data["refund_due"]

    login_admin_with_2fa(store.client)
    assert state() is None
    refund(store, order, fresh_code(store), amount="10.00")
    assert state() == "partly_refunded"
    assert report() == (float(total), 10.0, float(total - 10), 0.0)
    assert set_status(store, order, "cancelled").json()["refund_required"] is True
    assert state() == "refund_due"
    assert report() == (float(total), 10.0, float(total - 10), float(total - 10))
    refunds.lose_response = True
    assert refund(store, order, fresh_code(store)).status_code == 502
    assert state() == "refund_processing"
    refunds.lose_response = False
    assert refund(store, order, fresh_code(store)).status_code == 200
    assert state() == "refunded"
    # O vendido nao muda por causa do estorno; so o estornado e o liquido
    assert report() == (float(total), float(total), 0.0, 0.0)


def test_report_closes_with_every_kind_of_refund(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        add_order(db, "V-PAGO", "delivered", "paid", [], "200")
        add_order(db, "V-TOTAL", "delivered", "refunded", [("approved", "80")], "80")
        add_order(db, "V-TOTAL-NO-MP", "cancelled", "refunded", [], "50")
        add_order(db, "V-PARTE", "delivered", "paid", [("approved", "30"), ("failed", "70")], "100")
        add_order(db, "V-RETIROU", "delivered", "pay_on_pickup", [], "60")
        add_order(db, "V-VAI-RETIRAR", "confirmed", "pay_on_pickup", [], "45")
        add_order(db, "V-FALTA", "cancelled", "paid", [], "25")
        add_order(db, "V-RETIRADA-CANCELADA", "cancelled", "pay_on_pickup", [], "999")
        add_order(db, "V-NAO-PAGO", "cancelled", "failed", [], "999")
        db.commit()
        today = now_brasilia().date()
        report = sales_report(db, start=today, end=today)
    assert report["revenue"] == 515.0  # 200 + 80 + 50 + 100 + 60 + 25
    assert report["refunded"] == 160.0  # 80 + 50 + 30
    assert report["net_revenue"] == 355.0
    assert report["refund_due"] == 25.0
    assert report["to_receive_on_pickup"] == 45.0
    assert report["orders"] == 6
    assert report["average_ticket"] == 85.83
    for listing in ("by_day", "by_payment_method"):
        assert sum(row["total"] for row in report[listing]) == report["revenue"]


def test_screens_only_say_estornado_for_money() -> None:
    template = (FRONTEND / "templates/admin/_orders.html").read_text(encoding="utf-8")
    options = dict(re.findall(r'<option value="(\w+)">([^<]+)</option>', template))
    assert {state: options.get(state) for state in REFUND_LABELS} == REFUND_LABELS
    script = (FRONTEND / "static/js/admin/orders.js").read_text(encoding="utf-8")
    colors = re.search(r"REFUND_PILLS = \{(.*?)\}", script)
    assert colors and set(re.findall(r"(\w+):", colors[1])) == set(REFUND_LABELS)
    for path in [*FRONTEND.rglob("*.js"), *FRONTEND.rglob("*.html"), Path("app/services/order_admin_service.py")]:
        # "devolvidos" (varios produtos) e "devolver" continuam valendo para troca e estoque
        assert not re.search(r"\bdevolvido\b", path.read_text(encoding="utf-8"), re.I), path


@pytest.mark.parametrize("period, days", [("today", 1), ("7d", 7), ("30d", 30), ("all", 365)])
def test_the_home_screen_agrees_with_the_report(store: Store, period: str, days: int) -> None:  # noqa: F811
    today = now_brasilia().replace(hour=0, minute=0, second=0, microsecond=0)
    first = today - timedelta(days=days - 1)
    with store.db() as db:
        for number, (status, payment, rows, _) in CASES.items():
            add_order(db, number, status, payment, rows)
        add_order(db, "R-LEVOU", "delivered", "pay_on_pickup", [], "60")
        add_order(db, "R-AINDA-NAO", "confirmed", "pay_on_pickup", [], "70")
        # As duas pontas do periodo, na virada do dia de Brasilia
        for number, when, total in (
            ("D-DENTRO", first, "7"), ("D-FORA", first - timedelta(minutes=1), "9"),
        ):
            add_order(db, number, "confirmed", "paid", [], total)
            db.flush()
            db.scalar(select(Order).where(Order.order_number == number)).created_at = when.astimezone(timezone.utc)
        db.commit()
        home = build_admin_analytics(db, period=period)
        report = sales_report(db, start=first.date(), end=today.date())
    assert home["kpis"]["revenue"] == report["net_revenue"] > 0
    assert home["kpis"]["orders"] == report["orders"]
    assert home["kpis"]["avg_ticket"] == report["average_ticket"]
    assert round(sum(point["revenue"] for point in home["series"]), 2) == report["net_revenue"]
    assert report["to_receive_on_pickup"] == 70
