"""Desconto da campanha: cupom pessoal, criado no carrinho, que so vale enquanto a campanha esta no ar."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import func, select, update

from app.agents.base import store_campaign_context
from app.database.base import utc_now
from app.database.models import AuditLog, Campaign, Coupon, Order, User
from app.services import site_campaign_service as site
from app.services.campaign_coupon_service import clear_ended_coupons
from app.services.store_config_service import invalidate_store_settings_cache
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import (
    TEST_CUSTOMER_EMAIL,
    get_admin_totp_code,
    login_admin_with_2fa,
    register_customer_with_2fa,
)
from tests.test_admin_assistant import ask
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/assistant/campaigns"
PICKUP = {"fulfillment_mode": "store_pickup", "payment_method": "pickup_pix"}
PHONE = "11911112222"


def today() -> date:
    return now_brasilia().date()


def air(shop: Store, percent: int | None = 10, *, days: int = 5, uses: int | None = 1) -> int:
    """Poe no ar uma campanha nova, direto no banco."""
    options = {
        "discount_percent": percent,
        "ends_on": (today() + timedelta(days=days)).isoformat(),
        "uses_per_customer": uses,
    }
    with shop.db() as db:
        campaign = Campaign(
            title="Natal", season_or_event="Natal", message_template="Presentes.",
            metadata_json={"source": "admin_assistant", "site": options},
        )
        db.add(campaign)
        db.flush()
        site.set_active_campaign(db, campaign.id, actor=None)  # type: ignore[arg-type]
        db.commit()
        invalidate_store_settings_cache(db)
        return campaign.id


def confirm_phone(shop: Store, email: str = TEST_CUSTOMER_EMAIL) -> None:
    with shop.db() as db:
        db.execute(update(User).where(User.email == email).values(phone_verified_at=utc_now()))
        db.commit()


def shopper(shop: Store, email: str, phone: str = PHONE) -> TestClient:
    client = TestClient(shop.client.app)
    register_customer_with_2fa(
        client, {"email": email, "password": "Trilho!Verde82x", "full_name": "Pessoa Nova", "phone": phone}
    )
    confirm_phone(shop, email)
    client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    return client


def coupon_of(client: TestClient) -> dict[str, Any]:
    return client.get("/api/v1/cart").json()["campaign_coupon"]


def buy(client: TestClient, code: str | None) -> httpx.Response:
    return client.post(
        "/api/v1/checkout",
        json={**PICKUP, "customer_name": "Pessoa Nova", "customer_phone": "11999998888", "coupon_code": code},
    )


def error(response: httpx.Response) -> tuple[str, dict[str, Any]]:
    body = response.json()["error"]
    return body["message"], body["details"]


def issued(shop: Store) -> int:
    with shop.db() as db:
        return int(db.scalar(select(func.count(Coupon.id)).where(Coupon.campaign_id.is_not(None))) or 0)


# --- Nascimento do cupom ---


def test_first_item_in_the_cart_creates_one_personal_coupon(store: Store) -> None:  # noqa: F811
    confirm_phone(store)
    campaign_id = air(store)
    assert store.client.get("/api/v1/cart").json()["campaign_coupon"] is None
    assert issued(store) == 0  # carrinho vazio nao gera cupom

    cart = store.client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 2}).json()
    coupon = cart["campaign_coupon"]
    subtotal = Decimal(cart["subtotal"])
    assert coupon["status"] == "ready" and coupon["code"].startswith("10OFF-")
    assert Decimal(coupon["discount"]) == (subtotal / 10).quantize(Decimal("0.01"))
    assert Decimal(cart["total_amount"]) == subtotal + Decimal(cart["shipping_fee"]) - Decimal(coupon["discount"])
    store.add(1, product_id=2)
    assert coupon_of(store.client)["code"] == coupon["code"] and issued(store) == 1
    with store.db() as db:
        row = db.scalar(select(Coupon).where(Coupon.code == coupon["code"]))
        owner = db.scalar(select(User.id).where(User.email == TEST_CUSTOMER_EMAIL))
        assert (row.campaign_id, row.user_id, row.value) == (campaign_id, owner, Decimal("10"))


def test_visitor_is_invited_to_log_in_and_gets_the_coupon_after_it(store: Store) -> None:  # noqa: F811
    air(store)
    visitor = TestClient(store.client.app)
    cart = visitor.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1}).json()
    assert cart["campaign_coupon"]["status"] == "login" and cart["campaign_coupon"]["code"] is None
    assert Decimal(cart["campaign_coupon"]["discount"]) == 0 and issued(store) == 0
    register_customer_with_2fa(
        visitor, {"email": "v@teste.com", "password": "Trilho!Verde82x", "full_name": "Pessoa Nova", "phone": PHONE}
    )
    assert coupon_of(visitor)["status"] == "confirm_phone"
    confirm_phone(store, "v@teste.com")
    assert coupon_of(visitor)["status"] == "ready"


def test_campaign_without_discount_creates_nothing(store: Store) -> None:  # noqa: F811
    air(store, None)
    store.add(1)
    assert coupon_of(store.client) is None and issued(store) == 0


def test_many_tabs_at_once_create_a_single_coupon(store: Store) -> None:  # noqa: F811
    confirm_phone(store)
    store.add(1)
    air(store)
    barrier = Barrier(5)

    def load(_: int) -> str:
        tab = TestClient(store.client.app)
        tab.cookies.update(store.client.cookies)
        barrier.wait()
        return coupon_of(tab)["code"]

    with ThreadPoolExecutor(5) as pool:
        codes = set(pool.map(load, range(5)))
    assert len(codes) == 1 and issued(store) == 1


# --- Tentativas de abuso ---


def test_the_code_only_works_for_its_owner(store: Store) -> None:  # noqa: F811
    air(store, uses=None)
    code = coupon_of(shopper(store, "dona@teste.com"))["code"]
    thief = shopper(store, "outra@teste.com", "11933334444")
    stolen, unknown = buy(thief, code), buy(thief, "10OFF-NAOEXISTE")
    # A resposta nao revela que o codigo existe
    assert (stolen.status_code, error(stolen)) == (422, error(unknown))
    visitor = TestClient(store.client.app)
    visitor.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    assert visitor.post("/api/v1/cart/quote", json={"fulfillment_mode": "store_pickup", "coupon_code": code}).status_code == 422


def test_second_account_with_the_same_whatsapp_gets_nothing(store: Store) -> None:  # noqa: F811
    air(store)
    first, second = shopper(store, "a@teste.com"), shopper(store, "b@teste.com")
    second_code = coupon_of(second)["code"]
    order = buy(first, coupon_of(first)["code"])
    assert order.status_code == 201 and Decimal(order.json()["discount_amount"]) > 0
    assert error(buy(second, second_code)) == ("Você já usou o desconto desta campanha.", {"remove_coupon": True})
    assert coupon_of(second)["status"] == "unavailable"
    assert buy(second, None).status_code == 201  # sem o desconto a compra segue


def test_two_accounts_paying_together_get_one_discount(store: Store) -> None:  # noqa: F811
    air(store)
    clients = [shopper(store, "a@teste.com"), shopper(store, "b@teste.com")]
    codes = [coupon_of(client)["code"] for client in clients]
    barrier = Barrier(2)

    def pay(index: int) -> int:
        barrier.wait()
        return buy(clients[index], codes[index]).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(pay, range(2))) == [201, 422]
    with store.db() as db:
        assert db.scalar(select(func.count(Order.id)).where(Order.discount_amount > 0)) == 1


def test_cancelled_order_gives_the_discount_back(store: Store) -> None:  # noqa: F811
    air(store)
    client = shopper(store, "a@teste.com")
    code = coupon_of(client)["code"]
    assert buy(client, code).status_code == 201
    client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1})
    assert coupon_of(client)["status"] == "unavailable"
    with store.db() as db:
        db.execute(update(Order).values(status="cancelled"))
        db.commit()
    assert coupon_of(client)["status"] == "ready"


# --- Validade ---


def test_everything_stops_when_the_last_day_ends(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    air(store, days=0)
    used, waiting = shopper(store, "a@teste.com"), shopper(store, "b@teste.com", "11933334444")
    used_code, late_code = coupon_of(used)["code"], coupon_of(waiting)["code"]
    assert buy(used, used_code).status_code == 201  # o ultimo dia ainda vale

    tomorrow = now_brasilia() + timedelta(days=1)
    monkeypatch.setattr(site, "now_brasilia", lambda: tomorrow)
    assert coupon_of(waiting) is None
    assert error(buy(waiting, late_code)) == ("A campanha deste cupom terminou.", {"remove_coupon": True})
    with store.db() as db:
        assert clear_ended_coupons(db) == 1
        assert clear_ended_coupons(db) == 0
        # O usado fica: e o historico do pedido
        assert list(db.scalars(select(Coupon.code))) == [used_code]


def test_changing_the_percentage_changes_issued_coupons(store: Store) -> None:  # noqa: F811
    campaign_id = air(store, 50)
    client = shopper(store, "a@teste.com")
    code = coupon_of(client)["code"]
    with store.db() as db:
        campaign = db.get(Campaign, campaign_id)
        options = {**campaign.metadata_json["site"], "discount_percent": 5}
        campaign.metadata_json = {**campaign.metadata_json, "site": options}
        db.commit()
    order = buy(client, code).json()
    assert Decimal(order["discount_amount"]) == (Decimal(order["subtotal"]) * 5 / 100).quantize(Decimal("0.01"))


def test_a_new_campaign_ends_the_old_coupons(store: Store) -> None:  # noqa: F811
    air(store, 50)
    client = shopper(store, "a@teste.com")
    old = coupon_of(client)["code"]
    air(store, 5)
    assert error(buy(client, old))[0] == "A campanha deste cupom terminou."
    assert coupon_of(client)["percent"] == 5
    with store.db() as db:
        assert clear_ended_coupons(db) == 1
    assert issued(store) == 1


# --- Painel ---


def code_for(shop: Store) -> str:
    with shop.db() as db:
        db.execute(update(User).values(totp_last_step=None))
        db.commit()
    return get_admin_totp_code(step_offset=1)


def test_discount_goes_live_only_with_a_fresh_code(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    end = (today() + timedelta(days=3)).isoformat()
    body = {"title": "Natal", "season_or_event": "Natal", "text": "Presentes.", "discount_percent": 10, "ends_on": end}
    created = store.client.post(URL, json=body).json()
    assert created["site"]["discount_percent"] == 10 and created["site"]["badge"] == "10% OFF"
    assert created["site"]["active"] is False
    link = f"{URL}/{created['id']}/site"
    live = {"active": True, "headline": "Natal", "palette": "natal", "discount_percent": 10, "ends_on": end}

    assert store.client.put(link, json=live).status_code == 401
    assert store.client.put(link, json={**live, "code": "000000"}).status_code == 401
    with store.db() as db:
        assert site.live_offer(db) is None
    code = code_for(store)
    assert store.client.put(link, json={**live, "code": code}).json()["site"]["active"] is True
    assert store.client.put(link, json={**live, "code": code}).status_code == 401  # codigo ja usado
    page = store.client.get("/").text
    assert "10% de desconto em todos os produtos" in page and "1 compra por cliente" in page
    assert "com o cupom da campanha" in store.client.get("/produto/cafeteira-italiana-3-xicaras").text

    # Tirar do ar e imediato, sem codigo
    assert store.client.put(link, json={**live, "active": False}).status_code == 200
    with store.db() as db:
        assert site.live_offer(db) is None
        log = db.scalar(select(AuditLog).where(AuditLog.action == "campaign.site_on"))
        assert log.after_json["discount_percent"] == 10


@pytest.mark.parametrize(
    "wrong",
    [
        {"discount_percent": 0},
        {"discount_percent": 91},
        {"discount_percent": 10.5},
        {"discount_percent": 10, "ends_on": None},
        {"discount_percent": 10, "ends_on": (date.today() + timedelta(days=400)).isoformat()},
    ],
)
def test_wrong_discounts_are_refused(store: Store, wrong: dict[str, Any]) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    body = {"title": "Natal", "season_or_event": "Natal", "text": "Oi", "ends_on": today().isoformat(), **wrong}
    assert store.client.post(URL, json=body).status_code == 422


def test_personal_coupons_stay_out_of_the_coupon_screen(store: Store) -> None:  # noqa: F811
    air(store)
    shopper(store, "a@teste.com")
    login_admin_with_2fa(store.client)
    assert store.client.get("/api/v1/admin/store/coupons").json() == []
    with store.db() as db:
        coupon_id = db.scalar(select(Coupon.id))
    assert store.client.patch(f"/api/v1/admin/store/coupons/{coupon_id}", json={"is_active": False}).status_code == 404
    assert store.client.get(URL).json()["items"][0]["results"] == {"orders": 0, "discount": 0.0}


def test_assistant_only_uses_the_percentage_the_admin_wrote(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    args = {"title": "Natal", "season_or_event": "Natal", "text": "Tudo com 10% OFF.", "discount_percent": 10,
            "ends_on": today().isoformat()}
    card = ask(store, "Campanha de Natal, todos os produtos com 10% OFF", ("prepare_campaign", args)).body["proposals"][0]
    assert (card["discount_percent"], card["ends_on"], card["warnings"]) == (10, today().isoformat(), [])

    # 10 canecas nao sao 10 por cento, e data que passou nao serve
    invented = {**args, "ends_on": (today() - timedelta(days=1)).isoformat()}
    card = ask(store, "Campanha de Natal, tenho 10 canecas", ("prepare_campaign", invented)).body["proposals"][0]
    assert card["discount_percent"] is None and card["ends_on"] is None
    assert card["warnings"] == ["O texto fala em 10%, mas a campanha está sem cupom."]


def test_the_store_ai_knows_the_live_discount(store: Store) -> None:  # noqa: F811
    class Runtime:
        class tool_ctx:  # noqa: N801
            db = None

    with store.db() as db:
        Runtime.tool_ctx.db = db
        assert store_campaign_context(Runtime) == ""  # type: ignore[arg-type]
        air(store)
        assert "10% de desconto em todos os produtos" in store_campaign_context(Runtime)  # type: ignore[arg-type]
