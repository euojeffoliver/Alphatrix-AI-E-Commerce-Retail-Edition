"""O cliente entra com a senha e o codigo do WhatsApp. O painel continua no aplicativo autenticador."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from app.database.base import utc_now
from app.database.models import AccountCode, Customer, User
from app.services import account_access
from tests.seed_fixtures import TEST_ADMIN_EMAIL, TEST_ADMIN_PASSWORD, TEST_CUSTOMER_EMAIL, TEST_CUSTOMER_PASSWORD
from tests.test_account_access import FakeWhatsApp, _db, _login, _post, _totp, _user, whatsapp  # noqa: F401

EMAIL, PASSWORD, PHONE = "bia@example.com", "Jabuticaba@77", "5511988887777"


def _signup(client: TestClient, email: str = EMAIL, phone: str = "(11) 98888-7777") -> dict:
    answer = _post(client, "/auth/register", email=email, password=PASSWORD, full_name="Bia Souza", phone=phone)
    assert answer.status_code == 201, answer.text
    return answer.json()


def _verify(client: TestClient, step: dict, code: str) -> httpx.Response:
    return _post(client, "/auth/2fa/verify", challenge_token=step["challenge_token"], code=code)


def _me(client: TestClient) -> int:
    return client.get("/api/v1/auth/me").status_code


def _let_a_minute_pass(client: TestClient) -> None:
    with _db(client) as db:
        db.execute(update(AccountCode).values(last_sent_at=utc_now() - timedelta(seconds=61)))
        db.commit()


def _confirmed(client: TestClient, whats: FakeWhatsApp) -> None:
    step = _signup(client)
    assert _verify(client, step, whats.last_code()).status_code == 200
    client.cookies.clear()
    _let_a_minute_pass(client)


def test_signup_and_login_never_show_a_qr_code(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client)
    assert step["totp_qr_data_uri"] is None and step["totp_manual_secret"] is None
    assert _me(seeded_client) == 401
    assert _verify(seeded_client, step, whatsapp.last_code()).status_code == 200
    assert _me(seeded_client) == 200

    seeded_client.cookies.clear()
    _let_a_minute_pass(seeded_client)
    sent = len(whatsapp.sent)
    step = _login(seeded_client, PASSWORD, EMAIL).json()
    assert step["second_factor"] == "whatsapp" and len(whatsapp.sent) == sent + 1
    assert _me(seeded_client) == 401
    assert _verify(seeded_client, step, whatsapp.last_code()).json()["access_token"]


def test_a_wrong_or_used_code_opens_nothing(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client)
    code = whatsapp.last_code()
    wrong = "000000" if code != "000000" else "111111"
    assert _verify(seeded_client, step, wrong).status_code == 401
    assert _verify(seeded_client, step, code).status_code == 200
    seeded_client.cookies.clear()
    assert _verify(seeded_client, step, code).status_code == 401
    assert _me(seeded_client) == 401


def test_errors_make_the_person_wait(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client)
    code = whatsapp.last_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(3):
        assert _verify(seeded_client, step, wrong).status_code == 401
    held = _verify(seeded_client, step, code)
    assert held.status_code == 401 and "Aguarde" in held.json()["error"]["message"]


def test_coming_back_soon_uses_the_same_code(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    _signup(seeded_client)
    step = _login(seeded_client, PASSWORD, EMAIL).json()
    assert len(whatsapp.sent) == 1 and 0 < step["resend_after"] <= 60
    assert _verify(seeded_client, step, whatsapp.last_code()).status_code == 200


def test_a_wrong_number_can_be_fixed_only_before_confirming(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client, phone="11900000000")
    old_code = whatsapp.last_code()
    assert step["can_correct_phone"] is True
    again = _post(seeded_client, "/auth/2fa/resend", challenge_token=step["challenge_token"])
    assert again.json()["resend_after"] > 0 and len(whatsapp.sent) == 1
    fixed = _post(seeded_client, "/auth/2fa/resend", challenge_token=step["challenge_token"], phone="11988887777")
    assert fixed.status_code == 200, fixed.text
    assert whatsapp.sent[-1][0] == PHONE
    if old_code != whatsapp.last_code():
        assert _verify(seeded_client, step, old_code).status_code == 401
    assert _verify(seeded_client, fixed.json(), whatsapp.last_code()).status_code == 200
    with _db(seeded_client) as db:
        user = _user(db, EMAIL)
        assert user.phone == PHONE and user.phone_verified_at is not None
        assert db.query(Customer).filter(Customer.user_id == user.id).one().phone == PHONE

    seeded_client.cookies.clear()
    _let_a_minute_pass(seeded_client)
    step = _login(seeded_client, PASSWORD, EMAIL).json()
    assert step["can_correct_phone"] is False
    stolen = _post(seeded_client, "/auth/2fa/resend", challenge_token=step["challenge_token"], phone="11955554444")
    assert stolen.status_code == 422
    with _db(seeded_client) as db:
        assert _user(db, EMAIL).phone == PHONE


def test_signup_is_not_stuck_when_the_store_whatsapp_is_down(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    whatsapp.online = False
    opened = _signup(seeded_client)
    assert opened["access_token"] and opened["phone_required"] is True
    assert _me(seeded_client) == 200
    provisional = dict(seeded_client.cookies)

    # Confirmar depois troca a sessao provisoria por uma completa, sem derrubar a pessoa
    whatsapp.online = True
    assert _post(seeded_client, "/account/phone").json()["sent"] is True
    assert _post(seeded_client, "/account/phone/confirm", code=whatsapp.last_code()).status_code == 200
    assert _me(seeded_client) == 200
    seeded_client.cookies.clear()
    seeded_client.cookies.update(provisional)
    assert _me(seeded_client) == 401


def test_a_confirmed_account_never_opens_with_only_the_password(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    _confirmed(seeded_client, whatsapp)
    whatsapp.online = False
    refused = _login(seeded_client, PASSWORD, EMAIL)
    assert refused.status_code == 502 and "Tente de novo" in refused.json()["error"]["message"]
    assert _me(seeded_client) == 401


def test_email_takes_over_when_whatsapp_is_down(
    seeded_client: TestClient, whatsapp: FakeWhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    whatsapp.online = False
    mails: list[str] = []
    monkeypatch.setattr(account_access, "send_account_email", lambda _s, *, to, subject, body: mails.append(body) or True)
    step = _signup(seeded_client)
    assert step["second_factor"] == "email" and EMAIL not in step["message"]
    code = "".join(ch for ch in mails[-1].split("código é ")[1][:8] if ch.isdigit())
    entered = _verify(seeded_client, step, code).json()
    # O e-mail abre a conta, mas nao prova o numero
    assert entered["access_token"] and entered["phone_required"] is True


def test_the_panel_never_uses_the_whatsapp_code(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    with _db(seeded_client) as db:
        admin = _user(db, TEST_ADMIN_EMAIL)
        admin.phone, admin.phone_verified_at, admin.totp_verified = PHONE, utc_now(), False
        db.commit()
    step = _login(seeded_client, TEST_ADMIN_PASSWORD, TEST_ADMIN_EMAIL).json()
    assert step["enrollment_required"] is True and step["second_factor"] == "app"
    assert not whatsapp.sent and step["access_token"] is None


def test_a_customer_promoted_to_the_team_loses_the_whatsapp_session(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client)
    _verify(seeded_client, step, whatsapp.last_code())
    with _db(seeded_client) as db:
        db.execute(update(User).where(User.email == EMAIL).values(role="staff"))
        db.commit()
    assert _me(seeded_client) == 401
    assert _verify(seeded_client, step, whatsapp.last_code()).status_code == 401


def test_who_already_had_the_app_keeps_it(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _login(seeded_client, TEST_CUSTOMER_PASSWORD, TEST_CUSTOMER_EMAIL).json()
    assert step["second_factor"] == "app" and not whatsapp.sent
    assert _verify(seeded_client, step, _totp()).json()["access_token"]


def test_a_new_password_kills_the_waiting_step(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    _confirmed(seeded_client, whatsapp)
    old_step = _login(seeded_client, PASSWORD, EMAIL).json()
    start = _post(seeded_client, "/auth/forgot", email=EMAIL).json()
    step = _post(seeded_client, "/auth/forgot/code", token=start["token"], code=whatsapp.last_code()).json()
    assert step["needs_2fa"] is False
    saved = _post(seeded_client, "/auth/forgot/password", token=step["token"], new_password="Pitangueira@88")
    assert saved.status_code == 200, saved.text
    assert _post(seeded_client, "/auth/2fa/resend", challenge_token=old_step["challenge_token"]).status_code == 401


def test_changing_the_number_asks_for_the_password_and_warns_the_old_one(seeded_client: TestClient, whatsapp: FakeWhatsApp) -> None:  # noqa: F811
    step = _signup(seeded_client)
    _verify(seeded_client, step, whatsapp.last_code())
    _let_a_minute_pass(seeded_client)
    assert _post(seeded_client, "/account/phone", phone="11955554444").status_code == 422
    assert _post(seeded_client, "/account/phone", phone="11955554444", password="errada").status_code == 422
    assert _post(seeded_client, "/account/phone", phone="11955554444", password=PASSWORD).status_code == 200
    assert _post(seeded_client, "/account/phone/confirm", code=whatsapp.last_code()).status_code == 200
    assert whatsapp.sent[-1][0] == PHONE and "foi trocado" in whatsapp.sent[-1][1]


def test_mass_signup_stops_writing_to_unknown_numbers(
    seeded_client: TestClient, whatsapp: FakeWhatsApp, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(account_access, "_NEW_NUMBERS_LIMIT", 2)
    for number in range(4):
        _signup(seeded_client, email=f"p{number}@example.com", phone=f"1198888000{number}")
        seeded_client.cookies.clear()
    assert len(whatsapp.sent) == 2
