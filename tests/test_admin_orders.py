"""Pedidos no painel: estorno com 2FA, etapas, link do entregador, separacao, retirada e relatorio."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import json

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app.database.base import utc_now
from app.database.models import (
    NotificationRecipient,
    AuditLog,
    Inventory,
    NotificationDispatchLog,
    Order,
    OrderItem,
    PaymentRefund,
    PaymentTransaction,
    User,
)
from app.services.order_admin_service import picking_list, sales_report
from app.services.courier_delivery import LINK_TTL
from app.services.order_messages import ORDER_NOTICES_KEY
from app.services.staff_order_link import person_token
from app.services.panel_settings_service import set_panel_setting
from app.services.rbac_service import create_staff_user
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import (
    CUSTOMER_LOGIN_PAYLOAD,
    TEST_ADMIN_EMAIL,
    get_admin_totp_code,
    login_admin_with_2fa,
    login_with_2fa,
)
from tests.test_cart_survives_payment import Store, store  # noqa: F401


class Refunds:
    """Mercado Pago falso que guarda cada estorno pela chave de idempotencia."""

    def __init__(self, shop: Store) -> None:
        self.shop = shop
        self.calls: list[tuple[str, dict]] = []
        self.done: dict[str, dict] = {}
        self.fail_with: int | None = None
        self.lose_response = False
        self.list_fails: int | None = None
        shop.client.app.state.mercadopago_http_transport = httpx.MockTransport(self.api)

    def api(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/refunds"):
            return self.shop.api(request)
        if request.method == "GET":
            return httpx.Response(self.list_fails or 200, json=list(self.done.values()))
        key = request.headers["X-Idempotency-Key"]
        self.calls.append((key, json.loads(request.content)))
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"message": "x"})
        amount = self.calls[-1][1].get("amount") or self.shop.payments[request.url.path.split("/")[-2]]["transaction_amount"]
        self.done.setdefault(
            key, {"id": len(self.done) + 1, "status": "approved", "amount": amount, "date_created": utc_now().isoformat()}
        )
        if self.lose_response:
            raise httpx.ReadTimeout("sem resposta")
        return httpx.Response(201, json=self.done[key])


@pytest.fixture()
def refunds(store: Store) -> Refunds:  # noqa: F811
    return Refunds(store)


def paid_order(shop: Store, payment_id: str = "10", **checkout: object) -> dict:
    shop.add(2)
    order = shop.checkout(**checkout).json()
    shop.pay(order, payment_id)
    shop.notify(payment_id)
    assert shop.orders()[order["order_number"]] == ("confirmed", "paid")
    return order


def fresh_code(shop: Store) -> str:
    """Codigo valido e ainda nao usado, sem esperar o relogio virar."""
    with shop.db() as db:
        db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL)).totp_last_step = None
        db.commit()
    return get_admin_totp_code()


def refund(shop: Store, order: dict, code: str, **body: object) -> httpx.Response:
    return shop.client.post(
        f"/api/v1/admin/order-refunds/{order['order_number']}",
        json={"code": code, "reason": "Cliente desistiu da compra", **body},
    )


def test_full_refund_returns_money_and_stock_once(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    assert store.stock() == 3
    login_admin_with_2fa(store.client)
    code = fresh_code(store)
    done = refund(store, order, code)
    assert done.status_code == 200, done.text
    assert done.json()["payment_status"] == "refunded"
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded")
    assert store.stock() == 5
    assert refunds.calls[0][1] == {}  # estorno total vai sem valor

    # O aviso do Mercado Pago sobre o mesmo estorno nao devolve estoque de novo
    store.pay(order, "10", "refunded")
    store.notify("10")
    assert store.stock() == 5
    # Clique repetido, mesmo com codigo novo, nao devolve outra vez
    assert refund(store, order, fresh_code(store)).status_code == 422
    assert len(refunds.done) == 1
    with store.db() as db:
        log = db.scalar(select(AuditLog).where(AuditLog.action == "payment.refund_approved"))
        assert log.actor_identifier == TEST_ADMIN_EMAIL
        assert log.after_json["reason"] == "Cliente desistiu da compra"
        assert code not in json.dumps(log.after_json)


def test_late_approved_notice_does_not_undo_the_refund(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    assert refund(store, order, fresh_code(store)).status_code == 200
    # O pagamento ainda aparece como aprovado na consulta que ficou para tras
    store.notify("10")
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded")
    assert store.stock() == 5


def test_payment_link_is_created_with_the_order_as_key(store: Store, refunds: Refunds) -> None:  # noqa: F811
    keys: list[str | None] = []
    real = store.api

    def watch(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/checkout/preferences"):
            keys.append(request.headers.get("X-Idempotency-Key"))
        return real(request)

    store.client.app.state.mercadopago_http_transport = httpx.MockTransport(watch)
    store.add(1)
    order = store.checkout().json()
    assert keys == [f"checkout-{order['order_number']}"]


def test_refund_needs_a_new_2fa_code_every_time(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    url = f"/api/v1/admin/order-refunds/{order['order_number']}"
    login_admin_with_2fa(store.client)
    assert store.client.post(url, json={"reason": "Sem codigo nenhum"}).status_code == 422
    assert refund(store, order, "000000").status_code == 401
    code = fresh_code(store)
    first = refund(store, order, code, amount="1.00")
    assert first.status_code == 200, first.text
    reused = refund(store, order, code, amount="1.00")
    assert reused.status_code == 401
    assert len(refunds.done) == 1


def test_refund_refuses_visitors_customers_and_staff(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    assert refund(store, order, "123456").status_code == 403  # cliente dono do pedido
    store.client.cookies.clear()
    assert refund(store, order, "123456").status_code == 401
    with store.db() as db:
        admin = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
        create_staff_user(
            db,
            full_name="Vendas Loja",
            email="vendas@alphatrix.test",
            password="Cafezal@2026",
            permissions=["operations.read", "operations.write"],
            actor_user=admin,
            settings=store.settings,
        )
    login_with_2fa(store.client, email="vendas@alphatrix.test", password="Cafezal@2026")
    assert store.client.get("/api/v1/admin/orders").status_code == 200
    assert refund(store, order, "123456").status_code == 403
    assert refunds.calls == []


def test_refund_never_exceeds_what_was_paid(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    total = Decimal(order["total_amount"])
    login_admin_with_2fa(store.client)
    assert refund(store, order, fresh_code(store), amount=str(total + 1)).status_code == 422
    assert refund(store, order, "123456", amount="0").status_code == 422
    partial = refund(store, order, fresh_code(store), amount="10.00")
    assert partial.json()["payment_status"] == "paid"
    assert partial.json()["available_amount"] == float(total - 10)
    assert store.stock() == 3  # parcial nao mexe no estoque
    assert refund(store, order, fresh_code(store), amount=str(total)).status_code == 422
    rest = refund(store, order, fresh_code(store))
    assert rest.json()["payment_status"] == "refunded"
    assert refunds.calls[-1][1] == {"amount": float(total - 10)}
    assert store.stock() == 5


def test_lost_answer_is_found_and_not_asked_again(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    refunds.lose_response = True
    lost = refund(store, order, fresh_code(store), amount="10.00")
    assert lost.status_code == 502
    assert store.orders()[order["order_number"]] == ("confirmed", "paid")
    refunds.lose_response = False
    # Outro valor agora poderia somar duas devolucoes
    assert refund(store, order, fresh_code(store), amount="20.00").status_code == 422
    assert refund(store, order, fresh_code(store), amount="10.00").status_code == 200
    # A consulta achou o que ja tinha voltado: nenhum pedido novo de dinheiro
    assert len(refunds.calls) == 1 and len(refunds.done) == 1
    with store.db() as db:
        [done] = db.scalars(select(PaymentRefund))
        assert (done.status, done.amount, done.provider_refund_id) == ("approved", Decimal("10.00"), "1")


def test_request_that_never_arrived_is_repeated_with_the_same_key(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    refunds.fail_with = 503
    assert refund(store, order, fresh_code(store), amount="10.00").status_code == 502
    refunds.fail_with = None
    assert refund(store, order, fresh_code(store), amount="10.00").status_code == 200
    assert len(refunds.calls) == 2 and refunds.calls[0] == refunds.calls[1] and len(refunds.done) == 1


def test_refused_refund_changes_nothing_and_can_be_tried_again(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    refunds.fail_with = 400
    assert refund(store, order, fresh_code(store)).status_code == 422
    assert store.orders()[order["order_number"]] == ("confirmed", "paid")
    refunds.fail_with = None
    assert refund(store, order, fresh_code(store)).status_code == 200
    with store.db() as db:
        assert sorted(r.status for r in db.scalars(select(PaymentRefund))) == ["approved", "failed"]


def test_refund_after_shipping_does_not_restock(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    set_status(store, order, "shipped")
    refund(store, order, fresh_code(store))
    assert store.orders()[order["order_number"]] == ("shipped", "refunded")
    assert store.stock() == 3


def set_status(shop: Store, order: dict, status: str) -> httpx.Response:
    return shop.client.patch(
        f"/api/v1/admin/orders/{order['order_number']}/status", json={"status": status}
    )


def test_pickup_steps_and_counter_check(store: Store) -> None:  # noqa: F811
    order = paid_order(store, fulfillment_mode="store_pickup", shipping_address=None)
    number = order["order_number"]
    check = f"/api/v1/admin/orders/{number}/pickup-check"
    login_admin_with_2fa(store.client)
    picking = store.client.get("/api/v1/admin/orders-picking-list").json()
    assert [p["quantity"] for p in picking["products"]] == [2]
    ready = set_status(store, order, "ready_for_pickup")
    assert ready.json()["status_label"] == "Pronto para retirada"
    assert store.client.get("/api/v1/admin/orders-picking-list").json()["orders"] == []
    assert store.client.get(check).json()["verdict"] == "ok"
    set_status(store, order, "delivered")
    again = store.client.get(check).json()
    assert again["verdict"] == "stop" and "já foi retirado" in again["message"]

    login_with_2fa(store.client, **CUSTOMER_LOGIN_PAYLOAD)
    assert "Retirado" in store.client.get("/pedidos").text
    receipt = store.client.get(f"/pedidos/{number}/comprovante")
    assert receipt.status_code == 200 and number in receipt.text


def test_unpaid_order_cannot_move_forward(store: Store) -> None:  # noqa: F811
    store.add(1)
    order = store.checkout().json()
    login_admin_with_2fa(store.client)
    assert set_status(store, order, "shipped").status_code == 422
    assert store.orders()[order["order_number"]] == ("pending", "pending")


def _courier_link(store: Store, number: str, signed_for: str | None = None) -> str:  # noqa: F811
    with store.db() as db:
        person = db.scalar(select(NotificationRecipient).where(NotificationRecipient.event_type == "courier"))
        return f"/entrega/{number}/{person_token(store.settings, person, f'delivery:{signed_for or number}', LINK_TTL)}"


def test_courier_confirms_with_one_tap(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        db.add(NotificationRecipient(event_type="courier", recipient_name="Carlos", whatsapp_phone="5511977776666"))
        set_panel_setting(db, ORDER_NOTICES_KEY, {"shipped": True, "delivered": True})
        db.commit()
    order = paid_order(store, customer_name="Joana Vizinha")
    number = order["order_number"]
    login_admin_with_2fa(store.client)
    assert set_status(store, order, "preparing").status_code == 200
    store.client.cookies.clear()
    url = _courier_link(store, number)
    page = store.client.get(url)
    assert page.status_code == 200 and "Joana Vizinha" in page.text
    assert "Local de Retirada" in page.text
    with store.db() as db:
        for item in db.scalars(select(OrderItem)):
            assert item.product_name not in page.text and item.product_sku not in page.text
    assert store.orders()[number][0] == "preparing"  # abrir o link nao confirma nada
    store.client.post(f"{url}/saida")
    assert store.orders()[number][0] == "shipped"
    for _ in range(2):
        assert "Entrega confirmada" in store.client.post(f"{url}/entregue").text
    assert store.orders()[number][0] == "delivered"
    store.client.post(f"{url}/saida")  # botao antigo nao volta o pedido
    assert store.orders()[number][0] == "delivered"
    with store.db() as db:
        kinds = [n.event_type for n in db.scalars(select(NotificationDispatchLog))]
        assert kinds.count("order_delivered") == 1


def test_courier_link_cannot_be_guessed(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        db.add(NotificationRecipient(event_type="courier", recipient_name="Carlos", whatsapp_phone="5511977776666"))
        db.commit()
    first = paid_order(store)["order_number"]
    other = "AX-20260101-ABCDEF"
    assert store.client.get(f"/entrega/{first}/{'0' * 40}").status_code == 404
    assert store.client.get(_courier_link(store, first, signed_for=other)).status_code == 404
    assert store.client.post(f"/entrega/{first}/ç/entregue").status_code == 404
    assert store.orders()[first][0] == "confirmed"


def test_sales_report_groups_by_day_product_and_method(store: Store, refunds: Refunds) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    refund(store, order, fresh_code(store), amount="10.00")
    report = store.client.get("/api/v1/admin/orders-report").json()
    assert report["orders"] == 1
    assert report["revenue"] == float(order["total_amount"])
    assert report["net_revenue"] == float(Decimal(order["total_amount"]) - 10)
    assert report["by_product"][0]["quantity"] == 2
    assert report["by_payment_method"][0]["label"] == "Mercado Pago"
    bad = store.client.get("/api/v1/admin/orders-report?start=2026-02-01&end=2026-01-01")
    assert bad.status_code == 422


def test_order_search_finds_by_number_and_customer(store: Store) -> None:  # noqa: F811
    order = paid_order(store)
    login_admin_with_2fa(store.client)
    found = store.client.get("/api/v1/admin/orders", params={"search": f"#{order['order_number']}"})
    assert [o["order_number"] for o in found.json()["items"]] == [order["order_number"]]
    assert store.client.get("/api/v1/admin/orders?search=ninguem").json()["items"] == []
    with store.db() as db:
        assert db.scalar(select(PaymentTransaction.status)) == "approved"
        assert db.scalar(select(Order.recipient_name)) == "Cliente Teste"


def test_report_and_picking_list_do_not_query_once_per_order(store: Store) -> None:  # noqa: F811
    def queries(action: Callable[[Session], object]) -> int:
        seen: list[str] = []

        def count(_conn, _cursor, statement, *_rest) -> None:  # type: ignore[no-untyped-def]
            seen.append(statement)

        with store.db() as db:
            engine = db.get_bind()
            event.listen(engine, "before_cursor_execute", count)
            try:
                action(db)
            finally:
                event.remove(engine, "before_cursor_execute", count)
        return len(seen)

    with store.db() as db:
        db.execute(update(Inventory).values(quantity_available=100))
        db.commit()
    today = now_brasilia().date()
    screens = (picking_list, lambda db: sales_report(db, start=today, end=today))
    paid_order(store, payment_id="901")
    few = [queries(screen) for screen in screens]
    for number in range(3):
        paid_order(store, payment_id=f"91{number}")
    assert [queries(screen) for screen in screens] == few
