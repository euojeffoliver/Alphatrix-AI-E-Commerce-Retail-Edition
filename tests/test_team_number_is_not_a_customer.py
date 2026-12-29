"""Quem recebe os avisos da loja e escreve de volta nao e atendido pela IA como cliente."""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.core.channels.base import IncomingChannelMessage
from app.database.models import Conversation, HumanHandoff, NotificationRecipient, User, UserChannelBinding
from app.services.inbound_message_queue import is_from_team
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_customer_message_survives_crash import PHONE, Shop, shop  # noqa: F401
from tests.test_whatsapp_cloud import CLIENT, FakeMeta, connect, meta, receive, text  # noqa: F401


def _team(db: Any, phone: str, *, sector: str = "exchange", active: bool = True) -> None:
    db.add(NotificationRecipient(event_type=sector, recipient_name="Equipe", whatsapp_phone=phone, is_active=active))
    db.commit()


def _write(shop: Shop, body: str = "quero falar com um atendente") -> dict[str, Any]:  # noqa: F811
    jid = f"{PHONE}@s.whatsapp.net"
    event = {"Info": {"ID": "e1", "Chat": jid, "Sender": jid}, "Message": {"conversation": body}}
    reply = TestClient(shop.app).post(
        "/api/v1/webhooks/wuzapi", content=json.dumps({"type": "Message", "event": event}),
        headers={"X-Webhook-Token": "s" * 12, "content-type": "application/json"},
    )
    assert reply.status_code == 200
    return reply.json()


# O WhatsApp as vezes entrega o celular sem o 9
@pytest.mark.parametrize("saved", [PHONE, PHONE[2:], PHONE[:4] + PHONE[5:]])
@pytest.mark.parametrize("active", [True, False])
def test_team_message_is_not_answered_nor_kept(shop: Shop, saved: str, active: bool) -> None:  # noqa: F811
    with shop.db() as db:
        _team(db, saved, active=active)
    assert _write(shop) == {"status": "ignored", "reason": "team_number"}
    assert not shop.sent and not shop.waiting and not shop.count(HumanHandoff) and not shop.count(Conversation)


def test_courier_is_team_and_a_customer_is_still_answered(shop: Shop) -> None:  # noqa: F811
    with shop.db() as db:
        _team(db, "5511900001111", sector="courier")
    assert _write(shop)["status"] in {"queued", "processed"}


def test_official_api_answers_the_customer_and_not_the_team(store: Store, meta: FakeMeta) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    assert connect(store).status_code == 200
    with store.db() as db:
        _team(db, "5511933334444")
    ignored = receive(store, text("vocês têm cafeteira?", **{"from": "5511933334444"}))
    assert ignored.json() == {"status": "ignored", "reason": "team_number"} and not meta.sent
    both = {"messages": [
        *text("ok, recebi", "wamid.t", **{"from": "5511933334444"})["messages"], *text("oi", "wamid.c")["messages"],
    ]}
    assert receive(store, both).json()["processed_count"] == 1
    assert {sent["to"] for sent in meta.sent} == {CLIENT}
    with store.db() as db:
        assert db.scalar(select(func.count(Conversation.id))) == 1


def test_commands_and_verified_manager_keep_working(shop: Shop) -> None:  # noqa: F811
    def ignored(body: str) -> bool:
        with shop.db() as db:
            return is_from_team(db, IncomingChannelMessage(
                provider="wuzapi", channel="whatsapp_wuzapi", event_id="e", text=body,
                sender_phone_e164=f"+{PHONE}", sender_external_id=PHONE,
            ))

    with shop.db() as db:
        _team(db, PHONE)
    assert ignored("oi") and not ignored("APROVAR APR-ABC123") and not ignored("SAIR")
    with shop.db() as db:
        admin = db.scalar(select(User).where(User.role == "admin"))
        db.add(UserChannelBinding(
            user_id=admin.id, channel="whatsapp", external_id_e164=PHONE, is_verified=True,
            can_manage_catalog=True, can_approve_publish=True,
        ))
        db.commit()
    assert not ignored("oi")
