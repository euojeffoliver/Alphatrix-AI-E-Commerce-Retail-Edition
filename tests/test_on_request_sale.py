"""Venda sob encomenda: sem estoque, o cliente paga pelo site e so entao a loja busca com o fornecedor."""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select, text, update

from app.agents.product_answer import with_request_link
from app.agents.product_lookup import on_request_text
from app.database.models import Inventory, NotificationRecipient, Order, PaymentRefund, Product
from app.services.order_admin_service import picking_list, waiting_pickups
from app.services.staff_notifications import ON_REQUEST_LINE, split_link_button
from app.services.store_maintenance import send_low_stock_alert
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, login_admin_with_2fa, login_with_2fa
from tests.test_admin_orders import Refunds, fresh_code, refund, refunds  # noqa: F401
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, whatsapp  # noqa: F401

NOTE = "tamanho 42, cor azul"
DAYS = "7 a 15 dias"


def _on_request(store: Store, product_id: int = 1, *, stock: int = 0) -> str:  # noqa: F811
    """Liga a encomenda no produto e devolve o endereco dele na loja."""
    with store.db() as db:
        product = db.get(Product, product_id)
        product.on_request, product.on_request_days = True, DAYS
        product.inventory.quantity_available, product.inventory.quantity_reserved = stock, 0
        db.commit()
        return product.slug


def _ask(store: Store, quantity: int = 2, product_id: int = 1, note: str | None = NOTE) -> httpx.Response:  # noqa: F811
    return store.client.post(
        "/api/v1/cart/on-request", json={"product_id": product_id, "quantity": quantity, "note": note}
    )


def _paid(store: Store, **checkout: object) -> dict:  # noqa: F811
    assert _ask(store).status_code == 200
    order = store.checkout(**checkout)
    assert order.status_code == 201, order.text
    store.pay(order.json(), "10")
    store.client.get(f"/checkout/mercadopago/resultado/{order.json()['order_number']}")
    return order.json()


def _panel(store: Store, number: str) -> dict:  # noqa: F811
    return store.client.get(f"/api/v1/admin/orders/{number}").json()


def _move(store: Store, number: str, status: str) -> httpx.Response:  # noqa: F811
    return store.client.patch(f"/api/v1/admin/orders/{number}/status", json={"status": status})


# Cadastro


def test_the_store_turns_it_on_and_off_in_the_product_form(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    url = "/api/v1/admin/website/products"
    new = {"name": "Tênis de corrida", "sku": "TEN-1", "category_id": 1, "price": 199.9, "description": "Leve.",
           "quantity_available": 0, "on_request": True, "on_request_days": f"  {DAYS} "}
    made = store.client.post(url, json=new).json()
    assert (made["on_request"], made["on_request_days"], made["available_on_request"]) == (True, DAYS, True)

    # Quem edita so o preco nao desliga a encomenda
    kept = store.client.put(f"{url}/{made['id']}", json={"price": 189.9}).json()
    assert kept["on_request"] and kept["on_request_days"] == DAYS
    off = store.client.put(f"{url}/{made['id']}", json={"on_request": False, "on_request_days": ""}).json()
    assert (off["on_request"], off["on_request_days"], off["available_on_request"]) == (False, None, False)


# Vitrine e carrinho


def test_the_button_shows_only_without_stock(store: Store) -> None:  # noqa: F811
    slug = _on_request(store)
    page = store.client.get(f"/produto/{slug}").text
    assert "js-on-request" in page and DAYS in page and 'data-qty-input="detail-qty"' not in page
    assert "js-on-request" in store.client.get("/").text

    _on_request(store, stock=3)
    page = store.client.get(f"/produto/{slug}").text
    assert "js-on-request" not in page and 'data-qty-input="detail-qty"' in page


def test_a_product_that_is_only_out_of_stock_is_not_called_on_request(store: Store) -> None:  # noqa: F811
    with store.db() as db:
        db.execute(update(Inventory).where(Inventory.product_id == 1).values(quantity_available=0))
        db.commit()
    page = store.client.get("/").text
    assert "Sob encomenda" not in page and "Esgotado" in page
    assert _ask(store).status_code == 422


def test_asking_again_replaces_quantity_and_detail(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _ask(store, 2)
    [item] = _ask(store, 1, note="  tamanho   40 ").json()["items"]
    assert (item["quantity"], item["request_note"], item["on_request"]) == (1, "tamanho 40", True)
    assert item["on_request_days"] == DAYS
    assert _ask(store, 21).status_code == 422
    assert _ask(store, note="x" * 301).status_code == 422


def test_the_normal_buy_button_never_becomes_an_on_request_order(store: Store) -> None:  # noqa: F811
    _on_request(store, stock=2)
    store.add(2)
    with store.db() as db:
        db.execute(update(Inventory).values(quantity_available=0))
        db.commit()
    refused = store.checkout()
    assert refused.status_code == 422 and "em estoque" in refused.text
    assert not store.orders()
    # Direto pelo carrinho, sem aceitar o prazo, tambem nao
    assert store.client.post("/api/v1/cart/items", json={"product_id": 1, "quantity": 1}).status_code == 422


def test_what_the_visitor_asked_for_follows_into_the_account(store: Store) -> None:  # noqa: F811
    _on_request(store)
    store.client.post("/api/v1/auth/logout")
    store.client.cookies.clear()
    assert _ask(store).status_code == 200
    login_with_2fa(store.client, **CUSTOMER_LOGIN_PAYLOAD)
    [item] = store.client.get("/api/v1/cart").json()["items"]
    assert (item["quantity"], item["request_note"], item["on_request"]) == (2, NOTE, True)


# Pagamento


def test_it_is_paid_on_the_site_and_never_at_the_counter(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _ask(store)
    refused = store.checkout(fulfillment_mode="store_pickup", payment_method="pickup_card", shipping_address=None)
    assert refused.status_code == 422 and "paga pelo site" in refused.text
    assert not store.orders() and store.cart() == {1: 2}


def test_stock_that_came_back_before_paying_is_sold_normally(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _ask(store)
    _on_request(store, stock=5)
    order = store.checkout().json()
    assert order["items"][0]["on_request"] is False and store.stock() == 3


def test_changing_the_detail_makes_a_new_order(store: Store) -> None:  # noqa: F811
    """O pedido ainda nao pago nao pode seguir com o tamanho antigo."""
    _on_request(store)
    _ask(store)
    first = store.checkout().json()
    _ask(store, note="tamanho 40")
    second = store.checkout().json()
    assert second["order_number"] != first["order_number"]
    assert second["items"][0]["request_note"] == "tamanho 40"
    assert store.stock() == 0


def test_giving_up_without_paying_does_not_invent_stock(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _ask(store)
    order = store.checkout().json()
    login_admin_with_2fa(store.client)
    assert _move(store, order["order_number"], "cancelled").status_code == 200
    assert store.stock() == 0


def test_a_broken_payment_link_does_not_invent_stock(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _ask(store)
    store.client.app.state.mercadopago_http_transport = httpx.MockTransport(lambda _r: httpx.Response(500, json={}))
    assert store.checkout().status_code >= 400
    assert store.stock() == 0 and store.cart() == {1: 2}


# Avisos e painel


def test_the_team_the_customer_and_the_courier_read_the_right_thing(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    whatsapp.recipient("sales_reservation", SALES)
    whatsapp.recipient("courier", COURIER)
    _on_request(store)
    number = _paid(store)["order_number"]

    [team] = whatsapp.to(SALES)
    assert "Pedido: Sob encomenda, entrega" in team and "Motivo: " in team
    assert f"Detalhe: {NOTE}" in team and f"Prazo estimado: {DAYS}" in team
    assert "Comprar com o fornecedor" in team and "Separar os itens" not in team
    [customer] = whatsapp.to(CUSTOMER)
    assert "Encomenda confirmada" in customer and DAYS in customer and NOTE in customer
    assert "Prazo: até" not in customer

    login_admin_with_2fa(store.client)
    for step in ("arrived", "preparing"):
        assert _move(store, number, step).status_code == 200
    [courier] = whatsapp.to(COURIER)
    assert NOTE not in courier and "encomenda" not in courier.lower()


def test_the_order_waits_for_the_supplier_before_anything_else(store: Store) -> None:  # noqa: F811
    _on_request(store)
    number = _paid(store)["order_number"]
    assert store.stock() == 0
    assert "Aguardando fornecedor" in store.client.get("/pedidos").text

    login_admin_with_2fa(store.client)
    order = _panel(store, number)
    assert order["status_label"] == "Aguardando fornecedor"
    assert [step["value"] for step in order["next_statuses"]] == ["arrived", "cancelled"]
    assert (order["items"][0]["request_note"], order["items"][0]["request_days"]) == (NOTE, DAYS)
    assert _move(store, number, "preparing").status_code == 422
    with store.db() as db:
        assert picking_list(db)["orders"] == []

    def listed(status: str) -> list[str]:
        found = store.client.get("/api/v1/admin/orders", params={"status": status}).json()["items"]
        return [item["order_number"] for item in found]

    assert listed("waiting_supplier") == [number] and listed("open") == [number]
    assert listed("confirmed") == listed("arrived") == []

    assert _move(store, number, "arrived").json()["status_label"] == "Chegou na loja"
    assert listed("arrived") == [number] and listed("waiting_supplier") == []
    assert _move(store, number, "waiting_supplier").status_code == 422
    with store.db() as db:
        assert [row["order_number"] for row in picking_list(db)["orders"]] == [number]
    for step in ("preparing", "ready_for_courier", "shipped", "delivered"):
        assert _move(store, number, step).status_code == 200, step
    assert store.stock() == 0


def test_the_counter_does_not_hand_over_what_has_not_arrived(store: Store) -> None:  # noqa: F811
    _on_request(store)
    number = _paid(store, fulfillment_mode="store_pickup", shipping_address=None)["order_number"]
    login_admin_with_2fa(store.client)
    from app.services.order_admin_service import check_pickup

    with store.db() as db:
        assert check_pickup(db, number)["verdict"] == "stop" and waiting_pickups(db) == []
    _move(store, number, "arrived")
    with store.db() as db:
        assert check_pickup(db, number)["verdict"] == "ok"
        assert [row["code"] for row in waiting_pickups(db)] == [number]


def test_a_normal_order_does_not_get_the_supplier_steps(store: Store) -> None:  # noqa: F811
    store.add(1)
    order = store.checkout().json()
    store.pay(order, "10")
    store.notify("10")
    login_admin_with_2fa(store.client)
    assert _panel(store, order["order_number"])["status"] == "confirmed"
    assert _move(store, order["order_number"], "arrived").status_code == 422


@pytest.mark.parametrize(("arrived", "stock"), [(False, 0), (True, 2)])
def test_refund_returns_the_money_and_only_what_is_in_the_store(
    store: Store, refunds: Refunds, arrived: bool, stock: int  # noqa: F811
) -> None:
    """O fornecedor nao tinha: o dinheiro volta, e o estoque so cresce se o produto chegou mesmo."""
    _on_request(store)
    order = _paid(store)
    login_admin_with_2fa(store.client)
    code = fresh_code(store)
    if arrived:
        assert _move(store, order["order_number"], "arrived").status_code == 200
    assert refund(store, order, code).status_code == 200
    assert store.orders()[order["order_number"]] == ("cancelled", "refunded")
    assert store.stock() == stock
    with store.db() as db:
        assert db.scalar(select(PaymentRefund.status)) == "approved"


def test_mixed_order_takes_from_stock_only_what_exists(store: Store) -> None:  # noqa: F811
    _on_request(store)
    store.add(1, product_id=2)
    order = _paid(store)
    assert store.stock(1) == 0 and store.stock(2) == 4
    login_admin_with_2fa(store.client)
    assert _panel(store, order["order_number"])["status"] == "waiting_supplier"
    assert _move(store, order["order_number"], "cancelled").status_code == 200
    assert store.stock(1) == 0 and store.stock(2) == 5


def test_the_detail_is_encrypted_in_the_database(store: Store) -> None:  # noqa: F811
    _on_request(store)
    _paid(store)
    with store.db() as db:
        saved = db.scalar(text("SELECT request_note FROM order_items WHERE on_request"))
        assert saved and NOTE not in saved
        assert db.scalar(select(Order)).items[0].request_note == NOTE


def test_low_stock_alert_leaves_on_request_out(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    whatsapp.connect()
    whatsapp.recipient("delivery_manager", SALES)
    _on_request(store)
    with store.db() as db:
        assert db.scalar(select(NotificationRecipient.id))
        sku = db.get(Product, 1).sku
        send_low_stock_alert(db, store.settings, wuzapi_transport=whatsapp.transport)
    assert not any(sku in message for message in whatsapp.to(SALES))


# IA


@pytest.mark.parametrize("message", ["Quero reservar 1 unidade de {name}", "Tem {name}?", "Quero comprar {name}"])
def test_the_chat_offers_the_order_instead_of_saying_there_is_none(
    store: Store, whatsapp: WhatsApp, message: str  # noqa: F811
) -> None:
    slug = _on_request(store)
    with store.db() as db:
        name = db.get(Product, 1).name
    answer = store.client.post("/api/v1/chat/message", json={"message": message.format(name=name)}).json()["response"]
    assert "sob encomenda" in answer and DAYS in answer
    assert f"/produto/{slug}?encomendar=1" in answer
    assert store.cart() == {}


def test_the_code_adds_the_link_the_model_forgot() -> None:
    product = {"id": 1, "name": "Tênis de Corrida", "available_on_request": True, "on_request_days": DAYS,
               "on_request_link": "/produto/tenis?encomendar=1"}
    result = {"final_response": "O Tênis de corrida está sem estoque.",
              "tool_results": [{"ok": True, "tool": "get_product_details", "data": product}]}
    fixed = with_request_link(result, agent="sales", state={"tool_results": []})
    assert fixed["final_response"].endswith("/produto/tenis?encomendar=1")
    assert with_request_link(fixed, agent="sales", state={"tool_results": []}) == fixed
    other = {**result, "final_response": "Temos a cafeteira em estoque."}
    assert with_request_link(other, agent="sales", state={"tool_results": []}) == other


def test_on_whatsapp_the_link_becomes_a_button() -> None:
    link = "https://loja.example/produto/tenis?encomendar=1"
    body = on_request_text({"on_request_days": DAYS, "on_request_link": link})
    text_part, url, label = split_link_button(body)
    assert (url, label) == (link, "Encomendar") and ON_REQUEST_LINE not in text_part
    # Sem endereco publico, nenhum link quebrado
    assert "http" not in on_request_text({"on_request_days": None, "on_request_link": None})
