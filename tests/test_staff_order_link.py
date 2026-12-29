"""Link do pedido para a equipe de vendas: individual, com codigo no WhatsApp e so para o andamento."""

from __future__ import annotations

import re
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database.base import utc_now
from app.database.models import (
    AuditLog,
    NotificationDispatchLog,
    NotificationRecipient,
    Order,
    StaffAccessCode,
)
from app.exceptions import DomainValidationError
from app.logging_config import redact_sensitive_text
from app.services import staff_order_link as links
from app.services.order_admin_service import change_order_status
from app.services.order_messages import ORDER_NOTICES_KEY
from app.services.panel_settings_service import set_panel_setting
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import COURIER, CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401

OTHER = "5511966665555"
SITE = "https://loja.teste"


class Staff:
    """O celular de quem cuida das vendas: sem login na loja nem no painel."""

    def __init__(self, store: Store, whatsapp: WhatsApp) -> None:  # noqa: F811
        self.store, self.whatsapp = store, whatsapp
        store.settings.public_base_url = SITE
        whatsapp.connect()
        whatsapp.recipient("sales_reservation", SALES)
        self.phone = TestClient(store.client.app)

    def order(self, **checkout: object) -> tuple[str, str]:
        number = _paid_order(self.store, self.whatsapp, **checkout)
        return number, self.link(SALES)

    def link(self, phone: str) -> str:
        [message] = [m for m in self.whatsapp.to(phone) if "/equipe/pedido/" in m]
        return re.search(rf"{SITE}(/equipe/pedido/\S+)", message)[1]

    def code(self, phone: str = SALES) -> str:
        return re.findall(r"código é \*(\d{3} \d{3})\*", "\n".join(self.whatsapp.to(phone)))[-1]

    def enter(self, url: str) -> None:
        sent = self.phone.post(f"{url}/codigo", follow_redirects=False)
        assert sent.headers["location"].endswith("aviso=enviado")
        assert self.phone.post(f"{url}/entrar", data={"code": self.code()}).status_code == 200

    def mark(self, url: str, step: str) -> httpx.Response:
        return self.phone.post(f"{url}/situacao", data={"step": step})

    def status(self, number: str) -> str:
        with self.store.db() as db:
            return db.scalar(select(Order.status).where(Order.order_number == number))

    def person(self, **values: object) -> None:
        with self.store.db() as db:
            row = db.scalar(select(NotificationRecipient).where(NotificationRecipient.whatsapp_phone == SALES))
            for key, value in values.items():
                setattr(row, key, value)
            db.commit()


@pytest.fixture()
def staff(store: Store, whatsapp: WhatsApp) -> Staff:  # noqa: F811
    return Staff(store, whatsapp)


def test_the_code_opens_the_order_and_the_customer_is_told(staff: Staff) -> None:
    number, url = staff.order()

    locked = staff.phone.get(url).text
    assert "Enviar código" in locked and "final 7777" in locked
    assert "Cliente Teste" not in locked and "R$" not in locked

    staff.enter(url)
    page = staff.phone.get(url).text
    assert "Cliente Teste" in page and "Marcar: Em preparação" in page
    assert "Cancelar pedido" not in page and "Fazer estorno" not in page

    # Escolher so abre a pergunta; quem muda e o botao "Sim, continuar"
    question = staff.phone.get(f"{url}?confirmar=shipped").text
    assert "Deseja continuar?" in question and "O cliente recebe um aviso" not in question
    with staff.store.db() as db:
        set_panel_setting(db, ORDER_NOTICES_KEY, {"shipped": True, "delivered": False})
        db.commit()
    assert "O cliente recebe um aviso" in staff.phone.get(f"{url}?confirmar=shipped").text
    assert staff.status(number) == "confirmed"
    before = len(staff.whatsapp.to(CUSTOMER))
    assert "Situação atualizada." in staff.mark(url, "shipped").text
    assert staff.status(number) == "shipped" and len(staff.whatsapp.to(CUSTOMER)) == before + 1

    with staff.store.db() as db:
        entry = db.scalar(select(AuditLog).where(AuditLog.action == "order.status_updated"))
        assert (entry.actor_channel, entry.actor_identifier) == ("staff_link", "Equipe (final 7777)")
    login_admin_with_2fa(staff.store.client)
    history = staff.store.client.get(f"/api/v1/admin/orders/{number}").json()["history"]
    assert [(h["status_label"], h["by"]) for h in history] == [("Saiu para entrega", "Equipe (final 7777)")]

    # Pedido concluido: o link deixa de mostrar os dados
    staff.mark(url, "delivered")
    closed = staff.phone.get(url).text
    assert "já foi concluído" in closed and "Cliente Teste" not in closed


def test_opening_the_link_never_changes_or_sends_anything(staff: Staff) -> None:
    number, url = staff.order()
    before = len(staff.whatsapp.sent)
    for suffix in ("", "?confirmar=shipped", "?aviso=enviado", "/codigo", "/situacao"):
        staff.phone.get(url + suffix)
    assert staff.status(number) == "confirmed" and len(staff.whatsapp.sent) == before


@pytest.mark.parametrize("step", ["cancelled", "refunded", "pending", "ready_for_pickup", "x", ""])
def test_the_link_cannot_cancel_refund_or_invent_a_step(staff: Staff, step: str) -> None:
    number, url = staff.order()
    staff.enter(url)
    staff.mark(url, step)
    assert staff.status(number) == "confirmed"


def test_a_forwarded_link_is_useless_without_the_code(staff: Staff) -> None:
    number, url = staff.order()
    staff.enter(url)
    stranger = TestClient(staff.store.client.app)
    assert "Cliente Teste" not in stranger.get(url).text
    stranger.post(f"{url}/situacao", data={"step": "shipped"})
    assert staff.status(number) == "confirmed"
    # Nem o celular liberado entra no painel
    assert staff.phone.get(f"/api/v1/admin/orders/{number}").status_code == 401


def test_wrong_codes_run_out_and_new_ones_are_limited(staff: Staff) -> None:
    _number, url = staff.order()
    staff.phone.post(f"{url}/codigo")
    right = staff.code()
    wrong = f"{(int(right.replace(' ', '')) + 1) % 1_000_000:06d}"
    for _ in range(5):
        assert "Código errado" in staff.phone.post(f"{url}/entrar", data={"code": wrong}).text
    # Depois de cinco erros, nem o codigo certo entra
    assert "Código errado" in staff.phone.post(f"{url}/entrar", data={"code": right}).text
    assert "códigos demais" in staff.phone.post(f"{url}/codigo").text
    with staff.store.db() as db:
        failed = db.scalars(select(AuditLog).where(AuditLog.action == "staff_link.code_failed")).all()
        assert len(failed) == 6
        # O codigo nao fica escrito em lugar nenhum
        assert right not in "".join(row.message for row in db.scalars(select(NotificationDispatchLog)))
        assert right.replace(" ", "") not in db.scalar(select(StaffAccessCode.code_hash))


def test_the_code_works_once(staff: Staff) -> None:
    _number, url = staff.order()
    staff.enter(url)
    again = TestClient(staff.store.client.app)
    assert "Código errado" in again.post(f"{url}/entrar", data={"code": staff.code()}).text


@pytest.mark.parametrize("change", [{"is_active": False}, {"whatsapp_phone": OTHER}, {"event_type": "exchange"}])
def test_pausing_or_changing_the_person_cuts_access_at_once(staff: Staff, change: dict[str, object]) -> None:
    number, url = staff.order()
    staff.enter(url)
    staff.person(**change)
    page = staff.phone.get(url)
    assert page.status_code == 404 and "não vale mais" in page.text and number not in page.text
    staff.mark(url, "shipped")
    assert staff.status(number) == "confirmed"


def test_removing_the_person_cuts_access(staff: Staff) -> None:
    number, url = staff.order()
    staff.enter(url)
    with staff.store.db() as db:
        db.delete(db.scalar(select(NotificationRecipient).where(NotificationRecipient.whatsapp_phone == SALES)))
        db.commit()
        assert db.scalar(select(StaffAccessCode)) is None
    assert staff.phone.get(url).status_code == 404
    staff.mark(url, "shipped")
    assert staff.status(number) == "confirmed"


def test_the_link_expires_and_cannot_be_edited(staff: Staff, monkeypatch: pytest.MonkeyPatch) -> None:
    number, url = staff.order()
    person, expires, signature = url.rsplit("/", 1)[1].split("-")
    base = f"/equipe/pedido/{number}"
    for token in (
        f"{person}-{int(expires) + 999}-{signature}", f"{int(person) + 1}-{expires}-{signature}",
        f"{person}-{expires}-{'0' * 64}", "x",
    ):
        assert staff.phone.get(f"{base}/{token}").status_code == 404
    staff.enter(url)
    now = utc_now()
    monkeypatch.setattr(links, "utc_now", lambda: now + timedelta(days=7, seconds=1))
    assert staff.phone.get(url).status_code == 404


def test_each_person_gets_their_own_link_for_one_order(staff: Staff) -> None:
    staff.whatsapp.recipient("sales_reservation", OTHER)
    staff.whatsapp.recipient("courier", COURIER)
    staff.whatsapp.recipient("exchange", "5511955554444")
    number, url = staff.order()
    assert staff.link(OTHER) != url
    assert "/equipe/" not in "".join(staff.whatsapp.to(COURIER) + staff.whatsapp.to(CUSTOMER))
    # Um celular liberado para uma pessoa nao abre o link da outra
    staff.enter(url)
    assert "Cliente Teste" not in staff.phone.get(staff.link(OTHER)).text
    # A assinatura vale para um pedido so
    assert staff.phone.get(url.replace(number, "AX-20260101-AAAAAA")).status_code == 404


def test_pickup_order_tells_whether_to_charge(staff: Staff) -> None:
    number, url = staff.order(fulfillment_mode="store_pickup", shipping_address=None)
    staff.enter(url)
    page = staff.phone.get(url).text
    assert "Pago. Confira o nome do cliente" in page and "Marcar: Pronto para retirada" in page
    assert "Saiu para entrega" not in page
    staff.mark(url, "ready_for_pickup")
    assert "Pronto para retirada" in staff.phone.get(url).text


def test_without_a_public_address_the_message_has_no_link(staff: Staff) -> None:
    staff.store.settings.public_base_url = None
    _paid_order(staff.store, staff.whatsapp)
    assert staff.whatsapp.to(SALES) and "/equipe/" not in "".join(staff.whatsapp.to(SALES))


def test_a_late_tap_never_moves_the_order_back(staff: Staff) -> None:
    number, _url = staff.order()
    with staff.store.db() as db:
        order = db.scalar(select(Order).where(Order.order_number == number))
        order.status = "delivered"
        db.commit()
        with pytest.raises(DomainValidationError, match="já mudou"):
            change_order_status(
                db, staff.store.settings, order=order, target="shipped", actor=None,
                actor_channel="staff_link", notify=False, forward_only=True,
            )
    assert staff.status(number) == "delivered"


def test_the_signature_stays_out_of_the_server_log() -> None:
    line = "GET /equipe/pedido/AX-1/7-99-abcdef/situacao -> 303"
    assert redact_sensitive_text(line) == "GET /equipe/pedido/AX-1/[REDACTED]/situacao -> 303"
    assert "abc" not in redact_sensitive_text("GET /entrega/AX-1/abcdef -> 200")
