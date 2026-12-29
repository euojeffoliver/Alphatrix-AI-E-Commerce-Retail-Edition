"""Toda mensagem a equipe: empresa, responsavel cadastrado no painel, motivo e o resto do aviso."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.database.models import NotificationDispatchLog
from app.services.ai_product_pipeline import dispatch_approval_preview_whatsapp
from app.services.owner_alerts import notify_owner
from app.services.staff_notifications import CONNECTED_PHONE, addressed_to, dispatch_staff_notification
from app.services.store_config_service import update_store_settings
from app.services.wuzapi_service import add_recipient
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import CUSTOMER, SALES, WhatsApp, _paid_order, whatsapp  # noqa: F401

TOP = "LOJA TESTE - Loja Teste LTDA\n\nATENÇÃO: {}\n\n"


@pytest.fixture
def named(store: Store, whatsapp: WhatsApp) -> WhatsApp:  # noqa: F811
    with store.db() as db:
        update_store_settings(
            db, payload={"store_name": "Loja Teste", "legal_name": "Loja Teste LTDA"}, settings=store.settings
        )
    whatsapp.connect()
    return whatsapp


def _register(whats: WhatsApp, sector: str, name: str, phone: str) -> None:
    with whats.store.db() as db:
        add_recipient(db, event_type=sector, recipient_name=name, whatsapp_phone=phone)
        db.commit()


def _notify(whats: WhatsApp, event: str, text: str) -> None:
    with whats.store.db() as db:
        dispatch_staff_notification(
            department="x",
            event_type=event,
            message=text,
            db=db,
            settings=whats.store.settings,
            wuzapi_transport=whats.transport,
        )


@pytest.mark.parametrize("event", ["reservation", "exchange", "low_stock", "receiving_delivery", "human_handoff", "courier"])
def test_every_sector_uses_the_same_top(named: WhatsApp, event: str) -> None:
    sector = {"reservation": "sales_reservation", "low_stock": "delivery_manager", "receiving_delivery": "delivery_manager"}
    _register(named, sector.get(event, event), "Ana Souza", SALES)
    _notify(named, event, "ESTOQUE BAIXO\n\nKit Academia (AX-004): 1 un.\n\nVeja a sugestão de reposição no painel.")
    assert named.to(SALES) == [
        TOP.format("Ana Souza") + "ESTOQUE BAIXO\n\nKit Academia (AX-004): 1 un.\n\nVeja a sugestão de reposição no painel."
    ]


def test_each_person_sees_only_their_own_name(named: WhatsApp) -> None:
    other = "5511933332222"
    _register(named, "exchange", "Ana Souza", SALES)
    _register(named, "exchange", "Bruno Lima", other)
    _notify(named, "exchange", "Pedido: Troca de produto")
    assert named.to(SALES) == [TOP.format("Ana Souza") + "Pedido: Troca de produto"]
    assert named.to(other) == [TOP.format("Bruno Lima") + "Pedido: Troca de produto"]


def test_the_customer_never_gets_the_team_line(named: WhatsApp) -> None:
    _paid_order(named.store, named)
    assert named.to(CUSTOMER) and all("ATENÇÃO:" not in body for body in named.to(CUSTOMER))


def test_a_number_without_a_person_becomes_the_team() -> None:
    assert addressed_to("LOJA\nAviso", CONNECTED_PHONE) == "LOJA\n\nATENÇÃO: Equipe da loja\n\nAviso"
    assert addressed_to("LOJA\nAviso", None) == "LOJA\n\nATENÇÃO: Equipe da loja\n\nAviso"


def test_the_name_enters_once() -> None:
    first = addressed_to("LOJA\nAviso", "Ana")
    assert addressed_to(first, "Bruno") == "LOJA\n\nATENÇÃO: Bruno\n\nAviso"


def test_owner_alert_and_product_approval_follow_the_format(named: WhatsApp, monkeypatch: pytest.MonkeyPatch) -> None:
    settings, owner = named.store.settings, "5511900000000"
    monkeypatch.setattr(settings, "payment_owner_whatsapp", owner)
    _register(named, "delivery_manager", "Ana Souza", SALES)
    with named.store.db() as db:
        notify_owner(db, settings, subject="Conta trocada", body="Confira.", wuzapi_transport=named.transport)
        seen: list[str] = []
        dispatch_approval_preview_whatsapp(
            db,
            message="APROVACAO DE CATALOGO\nProduto: Kit",
            reference_code="AP-1",
            whatsapp_sender=lambda _phone, body: seen.append(body) or {"ok": True},
            settings=settings,
        )
        db.commit()
        saved = db.scalar(select(NotificationDispatchLog.message).where(NotificationDispatchLog.reference_code == "AP-1"))
    assert named.to(owner) == [TOP.format("Dono da loja") + "Conta trocada\n\nConfira."]
    assert seen == [TOP.format("Ana Souza") + "APROVACAO DE CATALOGO\nProduto: Kit"] == [saved]
