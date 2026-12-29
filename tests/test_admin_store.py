"""Calendario, cupons, frete por CEP, lembretes, reposicao, avaliacoes, saude e backup."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import sqlite3
import stat

import httpx
import pytest
from sqlalchemy import select, update

from app.agents.chat_service import ChannelEnvelope
from app.database.models import (
    Cart,
    CartItem,
    Coupon,
    Customer,
    Order,
    PaymentTransaction,
    Product,
    User,
    WebhookProcessedEvent,
)
from app.services import backup_service, store_maintenance
from app.services.cart_service import PIX_WAITING_DETAIL
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import (
    CUSTOMER_LOGIN_PAYLOAD,
    login_admin_with_2fa,
    login_with_2fa,
    unlock_security,
)
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import CUSTOMER, WhatsApp, _paid_order, _set_status, whatsapp  # noqa: F401

URL = "/api/v1/admin/store"


def as_customer(shop: Store) -> None:
    # Permite entrar de novo sem esperar o codigo de 30 segundos virar
    with shop.db() as db:
        db.execute(update(User).values(totp_last_step=None))
        db.commit()
    login_with_2fa(shop.client, **CUSTOMER_LOGIN_PAYLOAD)


def admin(shop: Store, method: str, path: str, **body: object) -> httpx.Response:
    return shop.client.request(method, f"{URL}{path}", **({"json": body} if body else {}))


def next_monday() -> datetime:
    today = now_brasilia().date()
    day = today + timedelta(days=7 - today.weekday())
    return datetime(day.year, day.month, day.day, 9)


@pytest.mark.parametrize(
    "path", ["/calendar", "/coupons", "/shipping-zones", "/reminders", "/restock", "/reviews", "/system-health"]
)
def test_customers_and_visitors_cannot_open_the_panel_data(store: Store, path: str) -> None:  # noqa: F811
    assert admin(store, "GET", path).status_code == 403
    store.client.cookies.clear()
    assert admin(store, "GET", path).status_code == 401


def test_calendar_books_blocks_moves_and_cancels(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    nine, eleven = next_monday(), next_monday() + timedelta(hours=2)
    block = admin(store, "POST", "/calendar/blocks", start=nine.isoformat(), reason="Reunião")
    assert block.status_code == 201, block.text
    booking = {"company_name": "Fornecedor Um", "item_quantity": "10 caixas"}
    taken = admin(store, "POST", "/calendar", start=nine.isoformat(), **booking)
    assert taken.status_code == 422
    booked = admin(store, "POST", "/calendar", start=eleven.isoformat(), **booking)
    assert booked.status_code == 201, booked.text
    delivery_id = booked.json()["id"]
    assert admin(store, "PATCH", f"/calendar/{delivery_id}", start=nine.isoformat()).status_code == 422
    # Bloqueio nao e entrega: nao pode ser reagendado nem cancelado como uma
    assert admin(store, "PATCH", f"/calendar/{block.json()['id']}", start=eleven.isoformat()).status_code == 404

    week = store.client.get(f"{URL}/calendar", params={"day": nine.date().isoformat()}).json()
    events = {event["start"]: event["kind"] for event in week["days"][0]["events"]}
    assert events == {"09:00": "block", "11:00": "delivery"}

    assert admin(store, "DELETE", f"/calendar/blocks/{block.json()['id']}").status_code == 204
    assert admin(store, "PATCH", f"/calendar/{delivery_id}", start=nine.isoformat()).status_code == 200
    assert admin(store, "DELETE", f"/calendar/{delivery_id}").status_code == 204
    week = store.client.get(f"{URL}/calendar", params={"day": nine.date().isoformat()}).json()
    assert week["days"][0]["events"] == []
    past = nine - timedelta(days=30)
    assert admin(store, "POST", "/calendar/blocks", start=past.isoformat()).status_code == 422


def test_shipping_by_cep_is_charged_from_the_table(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    wide = {"name": "Capital", "cep_start": "01000-000", "cep_end": "05999-999", "fee": "20.00"}
    near = {"name": "Centro", "cep_start": "01300-000", "cep_end": "01399-999", "fee": "7.50"}
    assert admin(store, "POST", "/shipping-zones", **{**wide, "cep_end": "00999-999"}).status_code == 422
    assert admin(store, "POST", "/shipping-zones", **wide).status_code == 201
    assert admin(store, "POST", "/shipping-zones", **near).status_code == 201

    as_customer(store)
    store.add(1)
    cart = store.client.get("/api/v1/cart").json()
    assert cart["shipping_by_cep"] is True and Decimal(cart["shipping_fee"]) == 0

    def quote(cep: str) -> httpx.Response:
        return store.client.post("/api/v1/cart/quote", json={"cep": cep})

    assert Decimal(quote("01310-100").json()["shipping_fee"]) == Decimal("7.50")
    assert Decimal(quote("05000000").json()["shipping_fee"]) == Decimal("20.00")
    assert quote("90000-000").status_code == 422
    assert store.checkout(shipping_address="Rua Sem Cep, 10 - Centro").status_code == 422
    order = store.checkout(shipping_cep="01310-100")
    assert order.status_code == 201, order.text
    assert Decimal(order.json()["shipping_fee"]) == Decimal("7.50")


def _confirm_whatsapp(shop: Store) -> None:
    """Cupom com limite por cliente so vale com o WhatsApp confirmado."""
    with shop.db() as db:
        db.execute(update(User).values(phone_verified_at=datetime.now(timezone.utc)))
        db.commit()


def test_coupon_rules_and_the_amount_sent_to_mercado_pago(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    coupon = {"code": "volta10", "kind": "percent", "value": "10", "max_uses": 1}
    created = admin(store, "POST", "/coupons", **coupon)
    assert created.status_code == 201 and created.json()["code"] == "VOLTA10"
    assert admin(store, "POST", "/coupons", **coupon).status_code == 422
    assert admin(store, "POST", "/coupons", **{**coupon, "code": "X95", "value": "95"}).status_code == 422

    as_customer(store)
    store.add(2)
    subtotal = Decimal(store.client.get("/api/v1/cart").json()["subtotal"])
    assert "Confirme o seu WhatsApp" in store.checkout(coupon_code="VOLTA10").text
    _confirm_whatsapp(store)
    assert store.checkout(coupon_code="NAOEXISTE").status_code == 422
    order = store.checkout(coupon_code="volta10").json()
    discount = (subtotal / 10).quantize(Decimal("0.01"))
    assert Decimal(order["discount_amount"]) == discount
    assert Decimal(order["total_amount"]) == subtotal - discount + Decimal(order["shipping_fee"])
    charged = store.preferences[-1]
    total = sum(Decimal(str(i["unit_price"])) * i["quantity"] for i in charged["items"])
    total += Decimal(str(charged.get("shipments", {}).get("cost", 0)))
    assert total == Decimal(order["total_amount"])

    # Uma vaga so: o segundo pedido nao entra
    store.pay(order, "10")
    store.notify("10")
    store.add(1)
    assert store.checkout(coupon_code="VOLTA10").status_code == 422
    with store.db() as db:
        db.execute(update(Coupon).values(max_uses=None, expires_at=datetime.now(timezone.utc) - timedelta(days=1)))
        db.commit()
    assert "venceu" in store.checkout(coupon_code="VOLTA10").text


def _coupon(shop: Store, **values: object) -> None:
    with shop.db() as db:
        db.add(Coupon(**{"code": "VOLTA10", "kind": "percent", "value": Decimal("10"), **values}))
        db.commit()


def _buy_with_coupon(shop: Store, payment_id: str) -> None:
    shop.add(1)
    order = shop.checkout(coupon_code="VOLTA10")
    assert order.status_code == 201, order.text
    shop.pay(order.json(), payment_id)
    shop.notify(payment_id)


def _quote(shop: Store) -> int:
    body = {"fulfillment_mode": "delivery", "coupon_code": "VOLTA10"}
    return shop.client.post("/api/v1/cart/quote", json=body).status_code


def test_coupon_is_once_per_customer_even_with_another_account(store: Store) -> None:  # noqa: F811
    _coupon(store)
    _confirm_whatsapp(store)
    _buy_with_coupon(store, "10")
    store.add(1)
    again = store.checkout(coupon_code="VOLTA10")
    assert again.status_code == 422 and "Você já usou este cupom" in again.text
    assert _quote(store) == 422

    # Outra conta: so passa se o WhatsApp do cadastro for de outra pessoa
    with store.db() as db:
        buyer = db.scalar(select(User).where(User.email == CUSTOMER_LOGIN_PAYLOAD["email"]))
        admin_user = db.scalar(select(User).where(User.role == "admin"))
        buyer.phone = admin_user.phone = "5511999998888"
        admin_id = admin_user.id
        db.commit()
    login_admin_with_2fa(store.client)
    store.add(1)
    assert "Você já usou este cupom" in store.checkout(coupon_code="VOLTA10").text
    with store.db() as db:
        other = db.get(User, admin_id)
        other.phone, other.phone_verified_at = "5511888887777", None
        db.commit()
    # Um numero qualquer digitado no cadastro nao basta
    assert "Confirme o seu WhatsApp" in store.checkout(coupon_code="VOLTA10").text
    _confirm_whatsapp(store)
    assert store.checkout(coupon_code="VOLTA10").status_code == 201


def test_coupon_can_be_free_of_the_customer_limit(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    coupon = {"code": "volta10", "kind": "percent", "value": "10"}
    created = admin(store, "POST", "/coupons", **coupon, max_uses_per_customer=None)
    assert created.status_code == 201 and created.json()["max_uses_per_customer"] is None
    default = admin(store, "POST", "/coupons", **{**coupon, "code": "UMAVEZ"})
    assert default.json()["max_uses_per_customer"] == 1
    as_customer(store)
    _buy_with_coupon(store, "10")
    _buy_with_coupon(store, "11")


def test_open_order_does_not_take_the_last_coupon_from_its_own_customer(store: Store) -> None:  # noqa: F811
    _coupon(store, max_uses=1)
    _confirm_whatsapp(store)
    store.add(1)
    first = store.checkout(coupon_code="VOLTA10").json()["order_number"]
    assert _quote(store) == 200
    again = store.checkout(coupon_code="VOLTA10")
    assert again.status_code == 201 and again.json()["order_number"] == first
    # Mudou o carrinho: o pedido antigo e cancelado e o novo fica com a vaga
    store.add(1)
    changed = store.checkout(coupon_code="VOLTA10")
    assert changed.status_code == 201 and changed.json()["order_number"] != first
    assert store.orders()[first][0] == "cancelled"
    # Para outra pessoa a vaga continua ocupada
    login_admin_with_2fa(store.client)
    store.add(1)
    taken = store.checkout(coupon_code="VOLTA10")
    assert taken.status_code == 422 and "limite de usos" in taken.text


def test_unpaid_pix_gets_one_reminder(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    store.add(1)
    number = store.checkout().json()["order_number"]
    with store.db() as db:
        order = db.scalar(select(Order).where(Order.order_number == number))
        order.created_at = datetime.now(timezone.utc) - timedelta(minutes=40)
        db.execute(update(PaymentTransaction).values(status="pending", status_detail=PIX_WAITING_DETAIL))
        db.commit()
    for _ in range(2):
        with store.db() as db:
            store_maintenance.send_payment_reminders(db, store.settings, wuzapi_transport=whatsapp.transport)
    [message] = whatsapp.to(CUSTOMER)
    assert number in message and "Pedido: Aguardando pagamento" in message


def test_abandoned_cart_only_for_who_accepted_and_sair_stops_it(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    store.add(1)

    def run() -> int:
        with store.db() as db:
            return store_maintenance.send_abandoned_cart_reminders(
                db, store.settings, hours=24, wuzapi_transport=whatsapp.transport
            )

    def age_cart() -> None:
        with store.db() as db:
            db.execute(update(CartItem).values(updated_at=datetime.now(timezone.utc) - timedelta(hours=30)))
            db.execute(update(Customer).values(phone=CUSTOMER))
            db.execute(update(Cart).values(reminded_at=None))
            db.commit()

    age_cart()
    assert run() == 0
    assert store.client.put("/api/v1/account/marketing-consent", json={"accept": True}).status_code == 200
    age_cart()
    assert run() == 1 and run() == 0
    assert "responda SAIR" in whatsapp.to(CUSTOMER)[0]

    with store.db() as db:
        reply = store.client.app.state.chat_service.process_message(
            db,
            envelope=ChannelEnvelope(
                text="Sair", session_id="wa-1", channel="whatsapp_wuzapi", sender_phone_e164=CUSTOMER
            ),
        )
    assert "não vai mais receber" in reply.response
    age_cart()
    assert run() == 0


def test_repurchase_reminder_goes_once(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    store.client.put("/api/v1/account/marketing-consent", json={"accept": True})
    number = _paid_order(store, whatsapp)
    _set_status(store, number, "shipped")
    _set_status(store, number, "delivered")
    with store.db() as db:
        old = datetime.now(timezone.utc) - timedelta(days=31)
        db.execute(update(Order).values(delivered_at=old, created_at=old))
        db.execute(update(Customer).values(phone=CUSTOMER))
        db.commit()
    sent = []
    for _ in range(2):
        with store.db() as db:
            sent.append(
                store_maintenance.send_repurchase_reminders(
                    db, store.settings, days_by_product={"1": 30}, wuzapi_transport=whatsapp.transport
                )
            )
    assert sent == [1, 0]
    assert "deve estar acabando" in whatsapp.to(CUSTOMER)[-1]


def test_restock_and_low_stock_alert(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    whatsapp.recipient("delivery_manager", "5511955554444")
    _paid_order(store, whatsapp)
    login_admin_with_2fa(store.client)
    item = next(i for i in admin(store, "GET", "/restock").json()["items"] if i["product_id"] == 1)
    assert item["sold"] == 2 and item["available"] == 3
    assert item["suggested"] == max(0, 2 + item["minimum"] - 3)
    with store.db() as db:
        db.execute(update(Product).where(Product.id != 1).values(is_active=False))
        db.get(Product, 1).inventory.min_stock_level = 3
        db.commit()
        first = store_maintenance.send_low_stock_alert(db, store.settings, wuzapi_transport=whatsapp.transport)
        again = store_maintenance.send_low_stock_alert(db, store.settings, wuzapi_transport=whatsapp.transport)
    assert (first, again) == (1, 0)
    assert "ESTOQUE BAIXO" in whatsapp.to("5511955554444")[-1]


def test_reviews_only_from_who_received_and_only_after_approval(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    review = {"product_id": 1, "rating": 5, "comment": "<b>Muito</b> boa"}
    send = lambda: store.client.post("/api/v1/account/reviews", json=review)  # noqa: E731
    number = _paid_order(store, whatsapp)
    assert send().status_code == 422
    _set_status(store, number, "shipped")
    _set_status(store, number, "delivered")
    as_customer(store)
    created = send()
    assert created.status_code == 201, created.text
    assert send().status_code == 422
    page = "/produto/1"
    assert "Muito" not in store.client.get(page).text
    login_admin_with_2fa(store.client)
    review_id = created.json()["id"]
    assert admin(store, "PATCH", f"/reviews/{review_id}", status="approved").status_code == 200
    html = store.client.get(page).text
    assert "&lt;b&gt;Muito&lt;/b&gt; boa" in html


@pytest.mark.sqlite_only
def test_daily_backup_restores_and_keeps_only_the_newest(store: Store, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(backup_service, "now_brasilia", lambda: datetime(2027, 1, 5, 4))
    folder = backup_service.backup_dir(store.settings)
    folder.mkdir(parents=True, exist_ok=True)
    for day in range(1, 21):
        (folder / f"auto_202612{day:02d}T030000Z.db").write_bytes(b"x")
    manual = folder / "alphatrix_backup_manual.db"
    manual.write_bytes(b"x")
    with store.db() as db:
        created = backup_service.run_daily_backup(db, store.settings)
        assert backup_service.run_daily_backup(db, store.settings) is None
    assert created is not None and stat.S_IMODE(os.stat(created).st_mode) == 0o600
    copy = sqlite3.connect(created)
    assert copy.execute("SELECT COUNT(*) FROM products").fetchone()[0] > 0
    copy.close()
    assert len(backup_service.list_backups(store.settings)) == store.settings.backup_keep_days
    assert manual.exists()


def test_failed_backup_tries_again(store: Store, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(backup_service, "now_brasilia", lambda: datetime(2027, 1, 6, 4))

    def broken(_settings: object) -> None:
        raise OSError("disco cheio")

    monkeypatch.setattr(backup_service, "create_backup", broken)
    with store.db() as db:
        assert backup_service.run_daily_backup(db, store.settings) is None
        assert db.scalar(select(WebhookProcessedEvent).where(WebhookProcessedEvent.event_id == "backup:2027-01-06")) is None


def test_health_panel_needs_the_2fa(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    assert admin(store, "GET", "/system-health").status_code == 403
    unlock_security(store.client)
    assert admin(store, "GET", "/system-health").json()["refunds_without_answer"] == 0


def test_new_client_env_has_strong_matching_passwords() -> None:
    from scripts.create_prod_env import DEPLOY_DIR, build_env

    text = build_env((DEPLOY_DIR / ".env.prod.example").read_text(encoding="utf-8"), "loja.teste.com.br")
    env = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
    values = {name: value.strip('"') for name, value in env.items()}
    assert "SUBSTITUA_AQUI" not in text and "seudominio" not in text
    assert f'{values["POSTGRES_APP_USER"]}:{values["POSTGRES_APP_PASSWORD"]}@' in values["DATABASE_URL"]
    assert values["POSTGRES_PASSWORD"] not in values["DATABASE_URL"]
    assert values["REDIS_PASSWORD"] in values["REDIS_URL"]
    assert len(values["SECRET_KEY"]) >= 48
    assert len(values["ADMIN_SETUP_CODE"]) == 19
    assert len(base64.urlsafe_b64decode(values["OFFSITE_BACKUP_KEY"])) == 32
