"""Reserva com escolha: retirar e pagar na loja, ou receber em casa e pagar pelo site."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.agents.chat_service import ChatService
from app.agents.sales_reservation import chosen_fulfillment, wants_other_fulfillment
from app.database.base import utc_now
from app.database.models import Inventory, NotificationRecipient, Order, Product, Reservation, ShippingZone, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.rag.rag_service import RagService
from app.services import courier_delivery, staff_order_link
from app.services.operations import pickups, reservations
from app.services.operations.reservations import DELIVERY, PICKUP
from app.services.order_messages import is_pickup_order
from app.services.pickup_deadline_service import pickup_deadline_from_today
from app.services.staff_notifications import (
    CANCEL_ACCOUNT_LINE,
    CART_LINE,
    RESERVATION_LINE,
    split_link_button,
    staff_reservation_link,
)
from app.timezone_utils import to_brasilia
from app.tools import registry
from tests.test_rag import DeterministicTokenEmbeddings
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, TEST_CUSTOMER_EMAIL, login_admin_with_2fa, login_with_2fa

PHONE = "5511988887777"
ADDRESS = "Rua das Flores, 120, Centro, São Paulo - SP"
CHAT = "/api/v1/chat/message"


@pytest.fixture(autouse=True)
def _ai_without_a_key(test_app: FastAPI) -> None:
    """A conversa segue pelas regras do codigo, sem chamar nenhum modelo."""
    settings = test_app.state.settings
    test_app.state.rag_service = RagService(settings=settings, embeddings=DeterministicTokenEmbeddings())
    test_app.state.chat_service = ChatService(
        settings=settings, rag_service=test_app.state.rag_service, use_configured_llm=False
    )


@pytest.fixture
def db(seeded_client: TestClient) -> Iterator[Any]:
    with seeded_client.app.state.db_manager.session_factory() as session:
        session.execute(update(Inventory).values(quantity_available=50, quantity_reserved=0))
        session.commit()
        yield session


def _reserve(db: Any, choice: str = PICKUP, **values: Any) -> dict[str, Any]:
    data = {"customer_name": "Maria Souza", "customer_phone": PHONE, "session_id": "wa-maria", **values}
    return reservations.create_reservation_logic(db, product_id=1, fulfillment=choice, **data)


def _row(db: Any, code: str) -> Reservation:
    db.expire_all()
    return db.scalar(select(Reservation).where(Reservation.reservation_code == code))


def _stock(db: Any) -> tuple[int, int]:
    db.expire_all()
    inventory = db.scalar(select(Inventory).where(Inventory.product_id == 1))
    return inventory.quantity_available, inventory.quantity_reserved


def _customer(db: Any) -> User:
    return db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(pickups, "notify_customer", lambda _db, _settings, **values: calls.append(values))
    return calls


@pytest.mark.parametrize(
    ("message", "choice"),
    [
        ("quero reservar para retirar na loja", PICKUP),
        ("passo aí amanhã para buscar", PICKUP),
        ("quero receber em casa", DELIVERY),
        ("entrega no meu endereço", DELIVERY),
        ("não vou retirar, entrega em casa", DELIVERY),
        ("não vou conseguir retirar, entrega aqui", DELIVERY),
        ("em vez de entregar em casa, vou retirar", PICKUP),
        ("Quero reservar 1 unidade da AX-001", None),
        ("retirar na loja ou receber em casa?", None),
    ],
)
def test_the_choice_is_read_from_the_message(message: str, choice: str | None) -> None:
    assert chosen_fulfillment(message) == choice


def test_short_answers_only_count_after_the_question() -> None:
    assert chosen_fulfillment("loja") is None and chosen_fulfillment("casa") is None
    assert chosen_fulfillment("loja", answering=True) == PICKUP
    assert chosen_fulfillment("casa", answering=True) == DELIVERY


def test_other_subjects_are_not_a_change_of_mind() -> None:
    assert wants_other_fulfillment("na verdade, entrega em casa")
    assert wants_other_fulfillment("mudei de ideia, vou buscar na loja")
    assert not wants_other_fulfillment("posso trocar o produto na loja?")
    assert not wants_other_fulfillment("vocês entregam em casa?")


def test_pickup_has_days_and_no_link(db: Any) -> None:
    done = _reserve(db)
    row = _row(db, done["reservation_code"])
    last_day = pickup_deadline_from_today(db)
    assert to_brasilia(row.expires_at).date() == last_day
    assert done["pickup_until"] == f"{last_day:%d/%m/%Y}"
    assert done["payment_url"] is None and done["ttl_minutes"] is None
    assert _stock(db) == (50, 1)


def test_delivery_has_minutes_and_a_link(db: Any) -> None:
    done = _reserve(db, DELIVERY)
    row = _row(db, done["reservation_code"])
    left = row.expires_at.replace(tzinfo=None) - utc_now().replace(tzinfo=None)
    assert timedelta(minutes=29) < left <= timedelta(minutes=30)
    assert done["payment_url"] == f"/reservas/{done['reservation_code']}" and done["pickup_until"] is None


def test_pickup_cannot_be_paid_online(seeded_client: TestClient, db: Any) -> None:
    code = _reserve(db, user_id=_customer(db).id)["reservation_code"]
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    refused = seeded_client.post(f"/api/v1/reservations/{code}/pay", json={"shipping_address": ADDRESS})
    assert refused.status_code == 422 and "retirar e pagar na loja" in refused.text
    page = seeded_client.get(f"/reservas/{code}").text
    assert "Retire e pague na loja até" in page and "resv-pay-form" not in page


def test_pickup_limit_counts_reservations_of_other_days(db: Any) -> None:
    for _ in range(reservations.pickup_limit(db)):
        code = _reserve(db, notes=str(_))["reservation_code"]
        _row(db, code).created_at = utc_now() - timedelta(days=2)
        db.commit()
    with pytest.raises(DomainValidationError, match="limite"):
        _reserve(db, notes="outra")
    assert _reserve(db, DELIVERY)["reservation_code"]


def test_counter_turns_pickup_into_a_sale_without_account(seeded_client: TestClient, db: Any) -> None:
    code = _reserve(db)["reservation_code"]
    price = db.get(Product, 1).price
    db.get(Product, 1).price = price + 10
    db.commit()
    url = f"/api/v1/admin/reservations/{code}/hand-over"
    assert seeded_client.post(url, json={"payment_method": "pickup_pix"}).status_code == 401

    assert login_admin_with_2fa(seeded_client).status_code == 200
    waiting = seeded_client.get("/api/v1/admin/pickups").json()["items"]
    assert [row["code"] for row in waiting] == [code] and waiting[0]["to_charge"]
    check = seeded_client.get(f"/api/v1/admin/orders/{code.lower()}/pickup-check").json()
    assert check["verdict"] == "charge" and check["reservation"]["can_hand_over"]

    assert seeded_client.post(url, json={"payment_method": "mercadopago_pix"}).status_code == 422
    done = seeded_client.post(url, json={"payment_method": "pickup_cash"})
    assert done.status_code == 200, done.text
    assert seeded_client.post(url, json={"payment_method": "pickup_cash"}).status_code == 422

    db.expire_all()
    order = db.scalar(select(Order).where(Order.order_number == done.json()["order_number"]))
    assert (order.status, order.user_id, order.payment_method) == ("delivered", None, "pickup_cash")
    # Vale o preco combinado na reserva, nao o que mudou depois
    assert order.total_amount == price and is_pickup_order(order)
    assert _row(db, code).status == "completed" and _stock(db) == (49, 0)
    assert seeded_client.get("/api/v1/admin/pickups").json()["items"] == []
    assert seeded_client.get(f"/api/v1/admin/orders/{code}/pickup-check").json()["verdict"] == "stop"
    # A mesma venda nao aparece duas vezes no Dashboard
    dashboard = json.dumps(seeded_client.get("/api/v1/admin/analytics").json())
    assert order.order_number in dashboard and code not in dashboard


def test_counter_refuses_delivery_and_expired(db: Any) -> None:
    actor = _customer(db)
    delivery = _reserve(db, DELIVERY)["reservation_code"]
    with pytest.raises(DomainValidationError, match="receber em casa"):
        pickups.hand_over_reservation(db, delivery, payment_method="pickup_pix", actor=actor)
    late = _reserve(db)["reservation_code"]
    _row(db, late).expires_at = utc_now() - timedelta(minutes=1)
    db.commit()
    with pytest.raises(DomainValidationError, match="venceu"):
        pickups.hand_over_reservation(db, late, payment_method="pickup_pix", actor=actor)
    assert _stock(db) == (50, 1)


def test_reminder_goes_once_on_the_day_before(seeded_client: TestClient, db: Any, told: list[dict[str, Any]]) -> None:
    settings = seeded_client.app.state.settings
    code = _reserve(db)["reservation_code"]
    assert pickups.remind_pickups(db, settings) == []
    row = _row(db, code)
    row.created_at = utc_now() - timedelta(days=2)
    row.expires_at = utc_now() + timedelta(hours=20)
    db.commit()
    assert pickups.remind_pickups(db, settings) == [code]
    assert pickups.remind_pickups(db, settings) == []
    assert len(told) == 1 and code in told[0]["message"] and "http" not in told[0]["message"]


def test_not_collected_goes_back_to_stock_and_the_customer_knows(
    seeded_client: TestClient, db: Any, told: list[dict[str, Any]]
) -> None:
    code = _reserve(db)["reservation_code"]
    _row(db, code).expires_at = utc_now() - timedelta(minutes=5)
    db.commit()
    reservations.expire_overdue_reservations(db, commit=True)
    assert _stock(db) == (50, 0)
    settings = seeded_client.app.state.settings
    assert pickups.tell_expired_pickups(db, settings) == [code]
    assert pickups.tell_expired_pickups(db, settings) == [] and len(told) == 1


def test_changing_keeps_code_and_stock(db: Any) -> None:
    code = _reserve(db)["reservation_code"]
    home = pickups.change_reservation(db, reservation_code=code, fulfillment=DELIVERY, sender_phone=PHONE)
    assert home["changed"] and home["payment_url"] and home["reservation_code"] == code
    store = pickups.change_reservation(db, reservation_code=code, fulfillment=PICKUP, session_id="wa-maria")
    assert store["changed"] and store["payment_url"] is None and _stock(db) == (50, 1)
    again = pickups.change_reservation(db, reservation_code=code, fulfillment=PICKUP, session_id="wa-maria")
    assert again["changed"] is False


def test_the_code_alone_does_not_let_a_stranger_change(db: Any) -> None:
    code = _reserve(db)["reservation_code"]
    for stranger in ({}, {"session_id": "wa-outro"}, {"sender_phone": "5521977776666"}):
        with pytest.raises(ResourceNotFoundError):
            pickups.change_reservation(db, reservation_code=code, fulfillment=DELIVERY, **stranger)


def test_changing_never_holds_the_product_past_the_first_deadline(db: Any) -> None:
    code = _reserve(db)["reservation_code"]
    _row(db, code).created_at = utc_now() - timedelta(days=90)
    db.commit()
    pickups.change_reservation(db, reservation_code=code, fulfillment=DELIVERY, sender_phone=PHONE)
    assert _row(db, code).status in {"active", "expired"}
    with pytest.raises(DomainValidationError):
        pickups.change_reservation(db, reservation_code=code, fulfillment=PICKUP, sender_phone=PHONE)


def _open_payment(client: TestClient, db: Any) -> tuple[str, str]:
    code = _reserve(db, DELIVERY, user_id=_customer(db).id)["reservation_code"]
    login_with_2fa(client, **CUSTOMER_LOGIN_PAYLOAD)
    paid = client.post(f"/api/v1/reservations/{code}/pay", json={"shipping_address": ADDRESS})
    assert paid.status_code == 200, paid.text
    return code, paid.json()["order_number"]


@pytest.fixture
def sandbox(seeded_client: TestClient) -> None:
    from tests.seed_fixtures import unlock_mercadopago

    assert login_admin_with_2fa(seeded_client).status_code == 200
    unlock_mercadopago(seeded_client)
    connected = seeded_client.post(
        "/api/v1/admin/integrations/mercadopago/connect-sandbox",
        json={"collector_email": "loja@alphatrix.local", "store_label": "ALPHATRIX"},
    )
    assert connected.status_code == 200
    seeded_client.post("/api/v1/auth/logout")


def test_home_delivery_charges_shipping_and_keeps_the_address(
    seeded_client: TestClient, db: Any, sandbox: None
) -> None:
    db.add(ShippingZone(name="Centro", cep_start=1000000, cep_end=1999999, fee=Decimal("12.50")))
    db.commit()
    code = _reserve(db, DELIVERY, user_id=_customer(db).id)["reservation_code"]
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    url = f"/api/v1/reservations/{code}"
    assert seeded_client.post(f"{url}/pay", json={}).status_code == 422
    outside = {"shipping_address": ADDRESS, "shipping_cep": "99999-999"}
    assert seeded_client.post(f"{url}/pay", json=outside).status_code == 422
    assert _row(db, code).status == "active"
    quote = seeded_client.post(f"{url}/quote", json={"cep": "01310-100"}).json()
    assert quote["shipping_fee"] == "12.50"
    paid = seeded_client.post(f"{url}/pay", json={"shipping_address": ADDRESS, "shipping_cep": "01310-100"})
    assert paid.status_code == 200, paid.text
    order = db.scalar(select(Order).where(Order.order_number == paid.json()["order_number"]))
    assert f"{order.total_amount:.2f}" == quote["total"] and order.shipping_address == ADDRESS
    assert not is_pickup_order(order)


def test_change_with_the_payment_page_open(seeded_client: TestClient, db: Any, sandbox: None) -> None:
    code, number = _open_payment(seeded_client, db)
    before = _stock(db)
    changed = pickups.change_reservation(
        db, reservation_code=code, fulfillment=PICKUP, session_id="wa-maria", settings=seeded_client.app.state.settings
    )
    assert changed["changed"] and changed["status"] == "active" and changed["payment_url"] is None
    assert db.scalar(select(Order.status).where(Order.order_number == number)) == "cancelled"
    assert before == (49, 0) and _stock(db) == (50, 1)


def test_change_after_paying_is_refused(seeded_client: TestClient, db: Any, sandbox: None) -> None:
    code, number = _open_payment(seeded_client, db)
    approved = seeded_client.post(
        f"/api/v1/orders/{number}/mercadopago/simulate", json={"decision": "approved", "payment_method": "pix"}
    )
    assert approved.status_code == 200
    with pytest.raises(DomainValidationError):
        pickups.change_reservation(db, reservation_code=code, fulfillment=PICKUP, session_id="wa-maria")


# ---- Conversa ----


def _say(client: TestClient, text: str, **extra: Any) -> dict[str, Any]:
    answer = client.post(CHAT, json={"message": text, **extra})
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_the_first_question_is_only_the_choice(seeded_client: TestClient, db: Any) -> None:
    first = _say(seeded_client, "Quero reservar 1 unidade da AX-001")
    assert "retirar" in first["response"] and "receber em casa" in first["response"]
    assert "telefone" not in first["response"].lower()
    second = _say(seeded_client, "casa", session_id=first["session_id"])
    assert "Nome completo" in second["response"] and "pagamento" not in second["response"].split("informe")[-1]


def test_site_visitor_must_log_in_to_pick_up(seeded_client: TestClient, db: Any) -> None:
    text = "Quero reservar 1 unidade da AX-001 para retirar na loja, meu nome é Ana Lima, telefone 11933332211, PIX"
    first = _say(seeded_client, text)
    assert "/login" in first["response"] and db.scalar(select(Reservation.id)) is None
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    second = _say(seeded_client, "já entrei, pode reservar para retirar", session_id=first["session_id"])
    assert "RES-" in second["response"] and "/reservas/" not in second["response"]
    assert db.scalar(select(Reservation)).fulfillment == PICKUP


def test_pretending_to_be_whatsapp_does_not_skip_the_login(seeded_client: TestClient, db: Any) -> None:
    text = "Quero reservar 1 unidade da AX-001 para retirar na loja, meu nome é Ana Lima, telefone 11933332211, PIX"
    answer = seeded_client.post(CHAT, json={"message": text, "channel": "whatsapp_wuzapi", "sender_phone_e164": "+5511933332211"})
    assert answer.status_code in {200, 422}
    assert db.scalar(select(Reservation.id)) is None


def test_changing_by_chat_after_reserving(seeded_client: TestClient, db: Any) -> None:
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    first = _say(
        seeded_client,
        "Quero reservar 1 unidade da AX-001 para retirar na loja, meu nome é Ana Lima, telefone 11933332211, PIX",
    )
    changed = _say(seeded_client, "Na verdade, prefiro receber em casa", session_id=first["session_id"])
    assert "Troca feita" in changed["response"] and "/reservas/RES-" in changed["response"]
    assert [row.fulfillment for row in db.scalars(select(Reservation))] == [DELIVERY]


def _tools(client: TestClient, db: Any, **values: Any) -> dict[str, Any]:
    context = registry.ToolContext(
        db=db,
        rag_service=client.app.state.rag_service,
        session_id="wa-maria",
        settings=client.app.state.settings.model_copy(update={"public_base_url": "https://loja.example.com"}),
        **values,
    )
    return registry.build_all_tools(context)


def test_whatsapp_uses_the_real_number_and_the_full_link(seeded_client: TestClient, db: Any) -> None:
    tools = _tools(seeded_client, db, channel="whatsapp_wuzapi", sender_phone_e164=PHONE)
    asked = {"product_id": 1, "customer_name": "Maria", "customer_phone": "21900001111"}
    pickup = json.loads(tools["create_reservation"].invoke({**asked, "fulfillment": PICKUP}))["data"]
    assert _row(db, pickup["reservation_code"]).customer_phone == PHONE and pickup["payment_url"] is None
    home = json.loads(tools["create_reservation"].invoke({**asked, "fulfillment": DELIVERY}))["data"]
    assert home["payment_url"] == f"https://loja.example.com/reservas/{home['reservation_code']}"


# ---- Botao no WhatsApp ----


def test_reservation_links_become_buttons() -> None:
    link = "https://loja.example.com/reservas/RES-20261227-ABC123"
    text, url, label = split_link_button(f"Reserva confirmada.\n\n{RESERVATION_LINE}{link}")
    assert (url, label) == (link, "Pagar reserva") and "http" not in text
    text, url, label = split_link_button(f"Pague em {link} quando quiser.")
    assert text == "Pague no botão abaixo quando quiser."
    assert url == link and label == "Abrir reserva"
    assert split_link_button("Veja https://outro.example.com/pagina agora.") is None


def test_every_whatsapp_link_is_a_button(seeded_client: TestClient, db: Any) -> None:
    settings = seeded_client.app.state.settings.model_copy(update={"public_base_url": "https://loja.example.com"})
    order = Order(order_number="AX-1", user_id=_customer(db).id, subtotal=1, shipping_fee=0, total_amount=1, shipping_address=ADDRESS)
    sales = NotificationRecipient(event_type="sales_reservation", recipient_name="Vendas", whatsapp_phone=PHONE)
    courier = NotificationRecipient(event_type="courier", recipient_name="Entrega", whatsapp_phone="5511900000001")
    db.add_all([order, sales, courier])
    db.commit()
    endings = {
        "Abrir entrega": courier_delivery.personal_link(db, settings, order, courier)[courier.whatsapp_phone],
        "Atualizar pedido": staff_order_link.personal_links(db, settings, order)[PHONE],
        "Dar baixa": staff_reservation_link(db, settings, "RES-20261227-ABC123"),
        "Abrir carrinho": f"{CART_LINE}https://loja.example.com/carrinho",
        "Cancelar troca": f"{CANCEL_ACCOUNT_LINE}https://loja.example.com/pagamentos/cancelar-troca?token=abc.def",
    }
    for label, ending in endings.items():
        text, url, shown = split_link_button(f"Aviso.{ending}")
        assert shown == label and url.startswith("https://loja.example.com/") and "http" not in text


def test_ai_reply_goes_out_as_a_button(seeded_client: TestClient) -> None:
    from app.services.inbound_message_queue import _MetaReply
    from app.services.staff_notifications import send_message

    sent: list[dict[str, Any]] = []
    adapter = SimpleNamespace(
        send_link_button=lambda **values: sent.append(values) or {"ok": True},
        send_text_message=lambda **values: pytest.fail("foi como texto"),
    )
    link = "https://loja.example.com/reservas/RES-20261227-ABC123"
    send_message(_MetaReply(adapter), PHONE, f"Pronto.\n\n{RESERVATION_LINE}{link}")
    assert sent[0]["url"] == link and sent[0]["label"] == "Pagar reserva"


def test_staff_button_survives_the_panel_login(seeded_client: TestClient) -> None:
    code = "RES-20261227-ABC123"
    go = seeded_client.get(f"/admin?tab=orders&retirada={code}", follow_redirects=False)
    assert go.headers["location"] == f"/admin/login?retirada={code}"
    assert f"retirada={code}" in seeded_client.get(go.headers["location"]).text
    odd = seeded_client.get("/admin?retirada=//evil.example", follow_redirects=False)
    assert odd.headers["location"] == "/admin/login"
