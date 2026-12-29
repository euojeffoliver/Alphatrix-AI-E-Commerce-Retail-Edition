"""Reserva sem login: ninguem ve a do outro, prende o estoque sozinho nem recebe o lembrete duas vezes."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.database.base import utc_now
from app.database.models import Inventory, Reservation, User
from app.exceptions import DomainValidationError
from app.services import whatsapp_cloud_service
from app.services.operations import reservations
from app.services.operations.common import _phone_matches
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, TEST_CUSTOMER_EMAIL, login_with_2fa

PHONE = "11 98888-7777"
LOOKUP = "/api/v1/reservations/lookup"


@pytest.fixture
def db(seeded_client: TestClient) -> Iterator[Any]:
    with seeded_client.app.state.db_manager.session_factory() as session:
        session.execute(update(Inventory).values(quantity_available=50, quantity_reserved=0))
        session.commit()
        yield session


def _reserve(db: Any, product_id: int = 1, **values: Any) -> str:
    data = {"customer_name": "Maria Souza", "customer_phone": PHONE, "session_id": "wa-maria", **values}
    return reservations.create_reservation_logic(db, product_id=product_id, **data)["reservation_code"]


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("(11) 98888-7777", "+5511988887777", True),
        ("5511988887777", "551188887777", True),  # o WhatsApp entrega alguns celulares sem o 9
        ("11988887777", "21988887777", False),
        ("88887777", "11988887777", False),
        ("", "", False),
        ("+351912345678", "351912345678", True),
    ],
)
def test_phones_are_compared_with_area_code(one: str, other: str, same: bool) -> None:
    assert _phone_matches(one, other) is same


def test_phone_alone_shows_nothing_to_a_stranger(seeded_client: TestClient, db: Any) -> None:
    code = _reserve(db)
    assert seeded_client.get(LOOKUP, params={"phone": PHONE}).json()["found"] is False
    page = seeded_client.get("/reservas", params={"phone": PHONE}).text
    assert code not in page and "Reserva não encontrada" in page
    found = seeded_client.get(LOOKUP, params={"code": code.lower()}).json()
    assert found["found"] and "Souza" not in found["customer_name"]


def test_typing_someones_phone_in_my_account_proves_nothing(seeded_client: TestClient, db: Any) -> None:
    code = _reserve(db)
    user = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
    user.phone, user.phone_verified_at = PHONE, None
    db.commit()
    login_with_2fa(seeded_client, **CUSTOMER_LOGIN_PAYLOAD)
    assert seeded_client.get(LOOKUP, params={"phone": PHONE}).json()["found"] is False
    assert "Souza" not in seeded_client.get(LOOKUP, params={"code": code}).json()["customer_name"]
    user.phone_verified_at = utc_now()
    db.commit()
    assert seeded_client.get(LOOKUP, params={"phone": PHONE}).json()["customer_name"] == "Maria Souza"


def test_codes_cannot_be_tried_in_bulk(seeded_client: TestClient) -> None:
    seeded_client.app.state.rate_limiter.max_requests = 5
    for path in ("/api/v1/reservations/RES-{}", "/reservas/RES-{}"):
        codes = [seeded_client.get(path.format(n)).status_code for n in range(7)]
        assert 429 not in codes[:5] and codes[5:] == [429, 429]


def test_each_product_does_not_get_its_own_limit(seeded_client: TestClient) -> None:
    seeded_client.app.state.rate_limiter.max_requests = 5
    codes = [seeded_client.patch(f"/api/v1/cart/items/{n}", json={"quantity": 1}).status_code for n in range(7)]
    assert 429 not in codes[:5] and codes[5:] == [429, 429]


def test_owner_finds_it_by_phone_in_the_same_chat_or_whatsapp(db: Any) -> None:
    code = _reserve(db)

    def find(**who: Any) -> dict[str, Any]:
        return reservations.lookup_reservation_logic(db, customer_phone=PHONE, mask_pii=True, **who)

    assert find(session_id="wa-maria")["reservation_code"] == code
    assert find(sender_phone="+5511988887777")["reservation_code"] == code
    assert not find(session_id="wa-outra", sender_phone="+5521988887777")["found"]


def test_one_person_cannot_hold_the_stock(db: Any) -> None:
    for product_id in (1, 2, 3):
        _reserve(db, product_id)
    for who in ({"session_id": "wa-nova"}, {"customer_phone": "11 97777-6666"}):
        with pytest.raises(DomainValidationError, match="3 reservas abertas"):
            _reserve(db, 4, **who)
    assert _reserve(db, 4, session_id="wa-joao", customer_phone="11 96666-5555")
    # Vencidas sem pagar tambem contam: reservar de novo a cada prazo prenderia o estoque para sempre
    db.execute(update(Reservation).values(expires_at=utc_now() - timedelta(seconds=1)))
    db.commit()
    for product_id in (1, 2, 3):
        _reserve(db, product_id)
    db.execute(update(Reservation).values(expires_at=utc_now() - timedelta(seconds=1)))
    db.commit()
    with pytest.raises(DomainValidationError, match="nas últimas 24 horas"):
        _reserve(db)


def test_reminder_goes_out_once_even_with_two_processes(
    db: Any, test_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = _reserve(db)
    db.execute(update(Reservation).values(expires_at=utc_now() + timedelta(seconds=60)))
    db.commit()
    sent: list[str] = []

    class Client:
        provider = "wuzapi"

        def send_text_message(self, *, phone: str, body: str) -> dict[str, Any]:
            sent.append(body)
            if len(sent) == 1:
                # O outro processo passa bem na hora do envio
                with test_app.state.db_manager.session_factory() as other:
                    again = reservations.notify_expiring_reservations(other, settings=test_app.state.settings)
                assert again["reminded_count"] == 0
            return {"data": {"Id": "1"}}

    monkeypatch.setattr(whatsapp_cloud_service, "build_whatsapp_sender", lambda *_a, **_k: (Client(), object()))
    result = reservations.notify_expiring_reservations(db, settings=test_app.state.settings)
    assert result["reminded_codes"] == [code] and len(sent) == 1
