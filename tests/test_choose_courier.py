"""Entrega: a loja escolhe quem leva ao preparar o pedido, so o escolhido e avisado, e nada se repete."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import httpx
import pytest
from sqlalchemy import func, select

from app.database.models import AuditLog, NotificationRecipient, Order, OrderCourier
from app.services.courier_delivery import tell_order_is_over
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_customer_messages import _use_domain
from tests.test_opening_hours_notices import MONDAY_OPEN, SATURDAY_NIGHT, Shop, shop  # noqa: F401
from tests.test_paid_notice_survives_crash import ready  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401

SECOND, THIRD = "5511977775555", "5511977774444"
NAMES = {COURIER: "Carlos", SECOND: "Bruno", THIRD: "Ana"}
REQUESTED, RELEASED, READY = "Entrega Solicitada", "Entrega passada para outra pessoa", "Pronto para buscar na loja"


class Team:
    """Loja com tres entregadores ativos e endereco publico."""

    def __init__(self, whats: WhatsApp) -> None:
        self.whats, self.store = whats, whats.store
        for phone in (SECOND, THIRD):
            whats.recipient("courier", phone)
        _use_domain(self.store, "loja.example.com")
        with self.store.db() as db:
            people = db.scalars(select(NotificationRecipient).where(NotificationRecipient.event_type == "courier"))
            self.ids = {}
            for person in people:
                person.recipient_name = NAMES[person.whatsapp_phone]
                self.ids[person.whatsapp_phone] = person.id
            db.commit()

    def sale(self, payment_id: str = "10") -> str:
        number = _paid_order(self.store, self.whats, payment_id)
        login_admin_with_2fa(self.store.client)
        return number

    def mark(self, number: str, status: str, courier: str | None = None) -> httpx.Response:
        body = {"status": status, "courier_id": self.ids[courier] if courier else None}
        return self.store.client.patch(f"/api/v1/admin/orders/{number}/status", json=body)

    def change(self, number: str, courier: str, replaces: str | None = None) -> httpx.Response:
        body = {"courier_id": self.ids[courier], "replaces": self.ids[replaces] if replaces else None}
        return self.store.client.put(f"/api/v1/admin/orders/{number}/courier", json=body)

    def detail(self, number: str) -> dict:
        return self.store.client.get(f"/api/v1/admin/orders/{number}").json()

    def link(self, phone: str) -> str:
        return re.findall(r"https://loja\.example\.com(/entrega/\S+)", "\n".join(self.whats.to(phone)))[-1]

    def told(self) -> list[int]:
        return [len(self.whats.to(phone)) for phone in (COURIER, SECOND, THIRD)]


@pytest.fixture
def team(ready: WhatsApp) -> Team:  # noqa: F811
    return Team(ready)


def test_the_whole_delivery_from_the_sale_to_the_door(team: Team) -> None:
    number = team.sale()
    assert team.told() == [0, 0, 0]
    assert 'só é avisado quando você marcar o pedido como "Em preparação"' in team.whats.to(SALES)[0]
    # Sem escolher, a preparacao nao comeca
    refused = team.mark(number, "preparing")
    assert refused.status_code == 422 and "Escolha o entregador" in refused.text
    assert team.store.orders()[number][0] == "confirmed"

    done = team.mark(number, "preparing", SECOND).json()
    assert done["courier_name"] == "Bruno" and done["courier_notify"] == "sent"
    assert not team.mark(number, "preparing", SECOND).json()["courier_notify"]
    assert team.told() == [0, 1, 0]
    message = team.whats.to(SECOND)[0]
    assert REQUESTED in message and "está em preparação, e avisamos quando estiver pronto" in message
    assert "R$" not in message and "Cafeteira" not in message

    customer = len(team.whats.to(CUSTOMER))
    for _ in range(2):
        assert team.mark(number, "ready_for_courier").status_code == 200
    assert team.told() == [0, 2, 0] and READY in team.whats.to(SECOND)[-1]
    assert len(team.whats.to(CUSTOMER)) == customer
    assert team.detail(number)["status_label"] == "Pronto, aguardando entregador"

    link = team.link(SECOND)
    assert "O pedido está pronto" in team.store.client.get(link).text
    team.store.client.post(f"{link}/saida")
    team.store.client.post(f"{link}/entregue")
    order = team.detail(number)
    assert order["status"] == "delivered" and order["courier"]["name"] == "Bruno"
    assert [step["status_label"] for step in order["history"]] == [
        "Em preparação", "Entregador: Bruno", "Em preparação", "Pronto, aguardando entregador",
        "Pronto, aguardando entregador", "Saiu para entrega", "Entregue",
    ]
    assert "Bruno" in order["history"][-1]["by"]


def test_changing_tells_both_and_the_old_link_stops_working(team: Team) -> None:
    number = team.sale()
    assert team.change(number, COURIER).status_code == 422  # antes da preparacao nao ha entrega
    team.mark(number, "preparing", COURIER)
    old = team.link(COURIER)
    team.mark(number, "ready_for_courier")
    assert team.change(number, SECOND, replaces=COURIER).json()["changed"]
    assert not team.change(number, SECOND, replaces=COURIER).json()["changed"]
    assert RELEASED in team.whats.to(COURIER)[-1] and team.told() == [3, 1, 0]
    assert "O pedido já está pronto" in team.whats.to(SECOND)[0]

    page = team.store.client.get(old).text
    assert "não está mais com você" in page and "Local de Entrega" not in page
    for step in ("saida", "nao-posso"):
        team.store.client.post(f"{old}/{step}")
    assert team.detail(number)["courier"]["name"] == "Bruno"
    assert team.store.orders()[number][0] == "preparing"
    team.store.client.post(f"{team.link(SECOND)}/saida")
    # Depois da saida nao troca mais
    assert team.change(number, THIRD, replaces=SECOND).status_code == 422


def test_who_cannot_go_leaves_the_list_only_for_that_order(team: Team) -> None:
    number = team.sale()
    team.mark(number, "preparing", COURIER)
    link, sales = team.link(COURIER), len(team.whats.to(SALES))
    assert "Não posso ir" in team.store.client.get(link).text
    for _ in range(2):
        assert "não está mais com você" in team.store.client.post(f"{link}/nao-posso").text
    [warning] = team.whats.to(SALES)[sales:]
    assert "Carlos não pode fazer a entrega" in warning and "/equipe/pedido/" in warning

    courier = team.detail(number)["courier"]
    assert courier["id"] is None and courier["declined"] == ["Carlos"]
    assert [person["name"] for person in courier["options"]] == ["Ana", "Bruno"]
    [item] = team.store.client.get("/api/v1/admin/orders").json()["items"]
    assert item["needs_courier"] and item["courier_name"] is None
    assert team.change(number, COURIER).status_code == 422
    assert team.mark(number, "ready_for_courier").status_code == 422
    assert team.change(number, SECOND).json()["changed"]
    # No pedido seguinte ele aparece de novo
    assert team.mark(team.sale("11"), "preparing", COURIER).status_code == 200


def test_when_everyone_declines_the_store_can_choose_again(team: Team) -> None:
    number = team.sale()
    team.mark(number, "preparing", COURIER)
    team.store.client.post(f"{team.link(COURIER)}/nao-posso")
    for phone in (SECOND, THIRD):
        team.change(number, phone)
        team.store.client.post(f"{team.link(phone)}/nao-posso")
    courier = team.detail(number)["courier"]
    assert courier["everyone_declined"] and len(courier["options"]) == 3
    assert team.change(number, COURIER).json()["changed"]
    assert team.detail(number)["courier"]["declined"] == ["Ana", "Bruno"]


@pytest.mark.parametrize("path", ["preparing", "change"])
def test_two_people_choosing_at_once_do_not_send_two_couriers(team: Team, path: str) -> None:
    number = team.sale()
    if path == "change":
        team.mark(number, "preparing", THIRD)
    before, start = team.told(), Barrier(2)

    def choose(phone: str) -> int:
        start.wait()
        if path == "change":
            return team.change(number, phone, replaces=THIRD).status_code
        return team.mark(number, "preparing", phone).status_code

    with ThreadPoolExecutor(2) as pool:
        codes = sorted(pool.map(choose, (COURIER, SECOND)))
    assert codes == ([200, 422] if path == "change" else [200, 200])
    told = team.told()
    assert sum(told[:2]) == 1 and told[2] - before[2] == (1 if path == "change" else 0)
    with team.store.db() as db:
        assert db.scalar(select(func.count(OrderCourier.order_id))) == 1


def test_a_link_is_personal_and_dies_when_the_person_is_paused(team: Team) -> None:
    number, other = team.sale(), team.sale("11")
    for one in (number, other):
        team.mark(one, "preparing", COURIER)
    link = team.link(COURIER)
    assert team.store.client.get(link).status_code == 200
    assert team.store.client.get(link.replace(other, number)).status_code == 404
    assert team.store.client.get(link[:-1] + ("0" if link[-1] != "0" else "1")).status_code == 404
    team.store.client.patch(f"/api/v1/admin/integrations/recipients/{team.ids[COURIER]}/toggle")
    assert team.store.client.get(link).status_code == 404
    # Com o entregador pausado, a loja volta a escolher
    assert all(item["needs_courier"] for item in team.store.client.get("/api/v1/admin/orders").json()["items"])
    assert team.change(number, SECOND).json()["changed"]


def test_one_courier_is_called_without_a_choice(ready: WhatsApp) -> None:  # noqa: F811
    number = _paid_order(ready.store, ready)
    assert ready.to(COURIER) == []
    login_admin_with_2fa(ready.store.client)
    done = ready.store.client.patch(f"/api/v1/admin/orders/{number}/status", json={"status": "preparing"})
    assert done.json()["courier_name"] == "Equipe" and len(ready.to(COURIER)) == 1


def test_a_store_without_couriers_still_prepares_the_order(store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
    number = _paid_order(store, whatsapp)
    login_admin_with_2fa(store.client)
    for status in ("preparing", "ready_for_courier", "shipped", "delivered"):
        done = store.client.patch(f"/api/v1/admin/orders/{number}/status", json={"status": status})
        assert done.status_code == 200 and done.json()["courier_name"] is None


def test_a_cancelled_order_stops_who_is_on_the_way(team: Team) -> None:
    number = team.sale()
    team.mark(number, "preparing", COURIER)
    team.mark(number, "cancelled")
    assert "Entrega cancelada" in team.whats.to(COURIER)[-1]
    # O estorno que vem depois nao avisa de novo
    with team.store.db() as db:
        order = db.scalar(select(Order).where(Order.order_number == number))
        tell_order_is_over(db, team.store.settings, order, wuzapi_transport=team.whats.transport)
    assert team.told() == [2, 0, 0]
    assert "foi cancelado" in team.store.client.get(team.link(COURIER)).text


def test_with_the_store_closed_only_what_still_counts_goes_out_at_the_opening(shop: Shop) -> None:  # noqa: F811
    team = Team(shop.whats)
    number = team.sale()
    assert team.mark(number, "preparing", COURIER).json()["courier_notify"] == "queued"
    assert team.change(number, SECOND, replaces=COURIER).json()["changed"]
    assert team.told() == [0, 0, 0]
    shop.at(MONDAY_OPEN)
    shop.look()
    shop.look()
    # Quem nem chegou a ser avisado nao recebe a troca
    assert team.told() == [0, 1, 0]
    assert "1 entrega." in team.whats.to(SECOND)[0] and "/entrega/" in team.whats.to(SECOND)[0]

    # Avisado com a loja aberta e trocado com ela fechada: os dois sabem na abertura seguinte
    shop.at(SATURDAY_NIGHT)
    team.change(number, THIRD, replaces=SECOND)
    team.mark(number, "ready_for_courier")
    assert team.told() == [0, 1, 0]
    shop.at(MONDAY_OPEN)
    shop.look()
    shop.look()
    assert team.told() == [0, 2, 1] and RELEASED in team.whats.to(SECOND)[-1]
    assert "1 entrega, 1 pedido pronto para buscar." in team.whats.to(THIRD)[0]
    assert "painel" not in team.whats.to(SECOND)[-1]


def test_changing_back_does_not_leave_anyone_with_the_wrong_message(team: Team) -> None:
    number = team.sale()
    team.mark(number, "preparing", COURIER)
    team.change(number, SECOND, replaces=COURIER)
    team.change(number, COURIER, replaces=SECOND)
    assert REQUESTED in team.whats.to(COURIER)[-1] and RELEASED in team.whats.to(SECOND)[-1]
    with team.store.db() as db:
        assert db.scalar(select(OrderCourier)).recipient_id == team.ids[COURIER]
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "order.courier_chosen")) == 3


def test_pickup_never_asks_for_a_courier(team: Team) -> None:
    team.store.add(1)
    done = team.store.checkout(fulfillment_mode="store_pickup", payment_method="pickup_pix", shipping_address=None)
    number = done.json()["order_number"]
    login_admin_with_2fa(team.store.client)
    assert team.mark(number, "preparing").status_code == 200
    assert team.mark(number, "ready_for_courier").status_code == 422
    assert team.change(number, COURIER).status_code == 422
    assert team.detail(number)["courier"] is None and team.told() == [0, 0, 0]
    team.store.client.cookies.clear()
    assert team.change(number, COURIER).status_code in {401, 403}
