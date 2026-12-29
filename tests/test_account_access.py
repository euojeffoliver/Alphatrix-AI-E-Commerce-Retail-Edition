"""Login em etapas, codigo pelo WhatsApp, senha esquecida, Redefinir do ADM e telefones cifrados."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.agents.orchestrator import classify_intent_deterministic
from app.config import Settings
from app.core.encryption_keys import reencrypt_all_secrets
from app.database.base import utc_now
from app.database.models import (
    AccountCode,
    AuditLog,
    Conversation,
    Customer,
    NotificationDispatchLog,
    User,
    WuzapiConfig,
)
from app.database.session import create_database_manager
from app.services import account_access
from app.services.order_admin_service import list_orders
from app.services.password_policy import is_common_password, validate_password
from app.services.security import encrypt_secret
from app.services.totp_service import compute_totp
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_CUSTOMER_EMAIL,
    TEST_CUSTOMER_PASSWORD,
    TEST_CUSTOMER_TOTP_SECRET,
    get_admin_totp_code,
    login_admin_with_2fa,
    login_customer_with_2fa,
    seed_verified_order,
    unlock_security,
)

PHONE = "5511977776655"
NEW_PASSWORD = "Jabuticaba@77"


class FakeWhatsApp:
    """WhatsApp da loja de mentira: guarda o que sairia e pode cair."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.online = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/session/status"):
            return httpx.Response(
                200,
                json={"code": 200, "success": True, "data": {"Connected": self.online, "LoggedIn": self.online}},
            )
        if request.url.path.endswith("/chat/send/text") and self.online:
            body = json.loads(request.content)
            self.sent.append((body["Phone"], body["Body"]))
            return httpx.Response(200, json={"code": 200, "success": True, "data": {"Id": "1"}})
        return httpx.Response(500, json={"success": False, "error": "offline"})

    def last_code(self) -> str:
        for _phone, body in reversed(self.sent):
            found = re.search(r"código é \*(\d{3}) (\d{3})\*", body)
            if found:
                return "".join(found.groups())
        raise AssertionError("nenhum codigo enviado")


@pytest.fixture()
def whatsapp(seeded_client: TestClient) -> Iterator[FakeWhatsApp]:
    fake = FakeWhatsApp()
    state = seeded_client.app.state  # type: ignore[attr-defined]
    state.wuzapi_http_transport = httpx.MockTransport(fake)
    with state.db_manager.session_factory() as db:
        db.add(
            WuzapiConfig(
                base_url="http://127.0.0.1:8080",
                user_token_enc=encrypt_secret("token-de-teste", state.settings),
                connected=True,
                logged_in=True,
            )
        )
        customer = _user(db)
        customer.phone = PHONE
        customer.phone_verified_at = utc_now()
        db.commit()
    yield fake


def _db(client: TestClient) -> Any:
    return client.app.state.db_manager.session_factory()  # type: ignore[attr-defined]


def _user(db: Any, email: str = TEST_CUSTOMER_EMAIL) -> User:
    user = db.scalar(select(User).where(User.email == email))
    assert user is not None
    return user


def _post(client: TestClient, path: str, **body: Any) -> httpx.Response:
    return client.post(f"/api/v1{path}", json=body)


def _totp(secret: str = TEST_CUSTOMER_TOTP_SECRET) -> str:
    return compute_totp(secret, for_time=int(time.time()))


def _login(client: TestClient, password: str, email: str = TEST_CUSTOMER_EMAIL) -> httpx.Response:
    return _post(client, "/auth/login", email=email, password=password)


def _reset(client: TestClient, email: str = TEST_CUSTOMER_EMAIL, **extra: Any) -> httpx.Response:
    with _db(client) as db:
        user_id = _user(db, email).id
        _user(db, TEST_ADMIN_EMAIL).totp_last_step = None
        db.commit()
    body = {"code": get_admin_totp_code(), "identity_checked": True, **extra}
    return _post(client, f"/admin/accounts/{user_id}/reset", **body)


# --- Login e senha -----------------------------------------------------------------------------


def test_wrong_login_and_wrong_password_look_the_same(seeded_client: TestClient) -> None:
    unknown = _login(seeded_client, "Qualquer@123", "ninguem@example.com")
    wrong = _login(seeded_client, "Qualquer@123")
    assert unknown.status_code == wrong.status_code == 401
    assert unknown.json()["error"]["message"] == wrong.json()["error"]["message"] == "Login ou senha errado."


@pytest.mark.parametrize("password", ["Senha2026!", "s3nh41234", "Flamengo10", "1q2w3e4r", "qwerty99", "Mariana#1"])
def test_common_passwords_are_refused(password: str) -> None:
    assert is_common_password(password)


def test_good_passwords_pass_and_own_name_does_not() -> None:
    assert validate_password(NEW_PASSWORD, email="bia@x.com", full_name="Bia Souza") == NEW_PASSWORD
    with pytest.raises(ValueError, match="nome ou e-mail"):
        validate_password("Tavares99", full_name="Ivo Tavares")


# --- Telefone da conta -------------------------------------------------------------------------


def test_signup_needs_a_phone_and_confirms_it_with_the_code(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    person = {"email": "nova@example.com", "password": NEW_PASSWORD, "full_name": "Nova Pessoa"}
    assert _post(seeded_client, "/auth/register", **person).status_code == 422
    created = _post(seeded_client, "/auth/register", phone="(11) 98888-7777", **person).json()
    assert created["second_factor"] == "whatsapp" and created["access_token"] is None
    assert "98888" not in created["message"] and created["totp_qr_data_uri"] is None
    assert whatsapp.sent[-1][0] == "5511988887777"
    entered = _post(
        seeded_client, "/auth/2fa/verify", challenge_token=created["challenge_token"], code=whatsapp.last_code()
    ).json()
    assert entered["access_token"] and entered["phone_required"] is False
    with _db(seeded_client) as db:
        assert _user(db, "nova@example.com").phone_verified_at is not None


def test_changing_a_confirmed_phone_needs_password_and_2fa_and_warns_the_old_number(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    login_customer_with_2fa(seeded_client)
    path, new = "/account/phone", "11955554444"
    assert _post(seeded_client, path, phone=new).status_code == 422
    assert _post(seeded_client, path, phone=new, password="errada", code="123456").status_code == 422
    changed = _post(seeded_client, path, phone=new, password=TEST_CUSTOMER_PASSWORD, code=_totp())
    assert changed.status_code == 200, changed.text
    with _db(seeded_client) as db:
        assert _user(db).phone == PHONE  # so vale depois de confirmar
    assert _post(seeded_client, "/account/phone/confirm", code=whatsapp.last_code()).status_code == 200
    assert whatsapp.sent[-1][0] == PHONE
    assert "foi trocado" in whatsapp.sent[-1][1]
    with _db(seeded_client) as db:
        assert _user(db).phone == "5511955554444"


def test_visitor_cannot_touch_the_phone(seeded_client: TestClient) -> None:
    assert _post(seeded_client, "/account/phone", phone=PHONE).status_code == 401


# --- Regras do codigo --------------------------------------------------------------------------


def test_code_expires_works_once_and_blocks_guessing(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    settings = seeded_client.app.state.settings  # type: ignore[attr-defined]
    with _db(seeded_client) as db:
        user = _user(db)
        issue = {"owner": user, "purpose": "forgot_password", "destination": PHONE, "limited": False}
        check = {"owner": user, "purpose": "forgot_password"}

        code = account_access.issue_code(db, settings, **issue)
        row = db.scalar(select(AccountCode))
        assert code not in (row.code_hash, row.destination)
        assert account_access.check_code(db, settings, code=code, **check)
        assert account_access.check_code(db, settings, code=code, **check) is None

        code = account_access.issue_code(db, settings, **issue)
        db.execute(text("UPDATE account_codes SET expires_at = '2020-01-01 00:00:00'"))
        db.commit()
        assert account_access.check_code(db, settings, code=code, **check) is None

        old = account_access.issue_code(db, settings, **issue)
        code = account_access.issue_code(db, settings, **issue)
        assert old == code or account_access.check_code(db, settings, code=old, **check) is None

        code = account_access.issue_code(db, settings, **issue)
        wrong = f"{(int(code) + 1) % 1_000_000:06d}"
        for _ in range(account_access.MAX_ATTEMPTS):
            assert account_access.check_code(db, settings, code=wrong, **check) is None
        assert account_access.check_code(db, settings, code=code, **check) is None


def test_resend_waits_a_minute_and_stops_after_three(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    settings = seeded_client.app.state.settings  # type: ignore[attr-defined]
    with _db(seeded_client) as db:
        user = _user(db)
        send = {"owner": user, "purpose": "forgot_password", "destination": PHONE}
        for _ in range(account_access.MAX_SENDS):
            account_access.issue_code(db, settings, **send)
            with pytest.raises(account_access.CodeLimitError, match="Aguarde"):
                account_access.issue_code(db, settings, **send)
            row = db.scalar(select(AccountCode))
            row.last_sent_at = utc_now() - timedelta(seconds=61)
            db.commit()
        with pytest.raises(account_access.CodeLimitError, match="suporte"):
            account_access.issue_code(db, settings, **send)


# --- Esqueci a senha ---------------------------------------------------------------------------


def test_forgot_password_needs_whatsapp_code_and_2fa(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    login_customer_with_2fa(seeded_client)
    old_session = dict(seeded_client.cookies)
    seeded_client.cookies.clear()
    with _db(seeded_client) as db:
        _user(db).totp_last_step = None
        db.commit()

    start = _post(seeded_client, "/auth/forgot", email=TEST_CUSTOMER_EMAIL).json()
    step = _post(seeded_client, "/auth/forgot/code", token=start["token"], code=whatsapp.last_code())
    assert step.status_code == 200, step.text
    token = step.json()["token"]
    # Codigo certo sem o 2FA nao libera a senha
    skipped = _post(seeded_client, "/auth/forgot/password", token=token, new_password=NEW_PASSWORD)
    assert skipped.status_code == 401
    assert _post(seeded_client, "/auth/forgot/2fa", token=token, code="000000").status_code == 401
    second = _post(seeded_client, "/auth/forgot/2fa", token=token, code=_totp())
    assert second.status_code == 200, second.text
    final = second.json()["token"]
    weak = _post(seeded_client, "/auth/forgot/password", token=final, new_password="Senha2026!")
    assert weak.status_code == 422
    saved = _post(seeded_client, "/auth/forgot/password", token=final, new_password=NEW_PASSWORD)
    assert saved.status_code == 200, saved.text
    again = _post(seeded_client, "/auth/forgot/password", token=final, new_password="Outra@Senha88")
    assert again.status_code == 401

    seeded_client.cookies.update(old_session)
    assert seeded_client.get("/api/v1/auth/me").status_code == 401
    seeded_client.cookies.clear()
    assert _login(seeded_client, TEST_CUSTOMER_PASSWORD).status_code == 401
    logged = _login(seeded_client, NEW_PASSWORD).json()
    assert logged["requires_2fa"] is True
    assert logged["enrollment_required"] is False  # o 2FA continua o mesmo
    assert "senha da sua conta foi trocada" in whatsapp.sent[-1][1]


def test_forgot_password_never_tells_who_has_an_account(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    answers = [
        _post(seeded_client, "/auth/forgot", email=email).json()
        for email in (TEST_CUSTOMER_EMAIL, "ninguem@example.com", TEST_ADMIN_EMAIL)
    ]
    assert len({answer["message"] for answer in answers}) == 1
    assert len(whatsapp.sent) == 1  # so o cliente recebeu; a conta do ADM fica fora
    for answer in answers[1:]:
        denied = _post(seeded_client, "/auth/forgot/code", token=answer["token"], code="123456")
        assert denied.status_code == 401
        assert denied.json()["error"]["message"].startswith("Código errado ou vencido")


# --- Redefinir pelo ADM ------------------------------------------------------------------------


def test_only_an_admin_with_the_tab_unlocked_manages_accounts(seeded_client: TestClient) -> None:
    url = "/api/v1/admin/accounts"
    assert seeded_client.get(url).status_code == 401
    login_customer_with_2fa(seeded_client)
    assert seeded_client.get(url).status_code == 403
    assert _reset(seeded_client).status_code == 403
    assert _post(seeded_client, "/admin/accounts/unlock", code="123456").status_code == 403
    login_admin_with_2fa(seeded_client)
    assert seeded_client.get(url).status_code == 403
    assert _reset(seeded_client).status_code == 403
    unlock_security(seeded_client)
    assert [row["email"] for row in seeded_client.get(url).json()["items"]] == [TEST_ADMIN_EMAIL]
    customers = seeded_client.get(url, params={"group": "customers"}).json()["items"]
    assert customers[0]["email"] == TEST_CUSTOMER_EMAIL
    with _db(seeded_client) as db:
        user = _user(db)
        user.phone, user_id = PHONE, user.id
        db.commit()
    assert PHONE not in seeded_client.get(url, params={"group": "customers"}).text
    assert seeded_client.get(f"{url}/{user_id}/phone").json() == {"phone": PHONE}
    with _db(seeded_client) as db:
        assert "account.phone_viewed" in {log.action for log in db.scalars(select(AuditLog))}
    _post(seeded_client, "/admin/accounts/lock")
    assert seeded_client.get(f"{url}/{user_id}/phone").status_code == 403
    assert seeded_client.get(url).status_code == 403


def test_reset_replaces_password_and_2fa_with_a_whatsapp_code(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    login_customer_with_2fa(seeded_client)
    customer_session = dict(seeded_client.cookies)
    seeded_client.cookies.clear()
    login_admin_with_2fa(seeded_client)
    unlock_security(seeded_client)
    assert _reset(seeded_client, identity_checked=False).status_code == 422
    assert _reset(seeded_client, code="000000").status_code == 401
    result = _reset(seeded_client)
    assert result.status_code == 200, result.text
    assert result.json()["sent"] is True
    assert result.json()["code"] is None

    seeded_client.cookies.clear()
    seeded_client.cookies.update(customer_session)
    assert seeded_client.get("/api/v1/auth/me").status_code == 401
    seeded_client.cookies.clear()
    # So o e-mail ou a senha antiga nao abrem nada
    assert _login(seeded_client, TEST_CUSTOMER_PASSWORD).status_code == 401
    code = whatsapp.last_code()
    assert _login(seeded_client, code).json()["new_password_token"]
    opened = _login(seeded_client, f"{code[:3]} {code[3:]}").json()  # recarregou a pagina
    assert opened["access_token"] is None
    created = _post(
        seeded_client, "/auth/access-reset", token=opened["new_password_token"], new_password=NEW_PASSWORD
    )
    assert created.status_code == 200, created.text
    body = created.json()
    # O codigo da redefinicao ja veio pelo WhatsApp da pessoa: ela entra sem pedir outro nem ler QR Code
    assert body["access_token"] and body["enrollment_required"] is False
    # O codigo morreu junto com a troca
    seeded_client.cookies.clear()
    assert _login(seeded_client, code).status_code == 401
    replay = _post(
        seeded_client, "/auth/access-reset", token=opened["new_password_token"], new_password=NEW_PASSWORD
    )
    assert replay.status_code == 401


def test_reset_shows_the_code_once_when_whatsapp_is_down(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    whatsapp.online = False
    login_admin_with_2fa(seeded_client)
    unlock_security(seeded_client)
    result = _reset(seeded_client)
    assert result.json()["sent"] is False
    assert result.headers["cache-control"] == "no-store"
    code = result.json()["code"]
    assert _login(seeded_client, code).json()["new_password_token"]
    with _db(seeded_client) as db:
        stored = json.dumps([log.after_json for log in db.scalars(select(AuditLog))])
        assert "account.access_reset" in {log.action for log in db.scalars(select(AuditLog))}
        assert code not in stored
        assert db.scalars(select(NotificationDispatchLog)).all() == []


def test_new_number_is_not_trusted_until_its_code_is_used(
    seeded_client: TestClient, whatsapp: FakeWhatsApp
) -> None:
    login_admin_with_2fa(seeded_client)
    unlock_security(seeded_client)
    assert _reset(seeded_client, new_phone="(21) 96666-5555").json()["sent"] is True
    phones = [phone for phone, _body in whatsapp.sent]
    assert phones == ["5521966665555", PHONE]  # o numero antigo so recebe o aviso
    assert "código é" not in whatsapp.sent[-1][1]
    with _db(seeded_client) as db:
        assert _user(db).phone_verified_at is None
    assert _login(seeded_client, whatsapp.last_code()).status_code == 200
    with _db(seeded_client) as db:
        assert _user(db).phone_verified_at is not None


def test_admin_cannot_reset_the_own_account(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client)
    unlock_security(seeded_client)
    assert _reset(seeded_client, TEST_ADMIN_EMAIL).status_code == 422
    assert _login(seeded_client, TEST_ADMIN_PASSWORD, TEST_ADMIN_EMAIL).status_code == 200


# --- Telefones cifrados ------------------------------------------------------------------------


def _file_bytes(folder: Path) -> bytes:
    return b"".join(path.read_bytes() for path in folder.glob("banco.db*"))


def _settings(folder: Path, **extra: Any) -> Settings:
    base = {"secret_key": "chave-de-teste-com-mais-de-32-caracteres"}
    return Settings(
        _env_file=None,
        app_env="testing",
        database_url=f"sqlite:///{folder / 'banco.db'}",
        redis_url=None,
        **{**base, **extra},
    )


@pytest.mark.sqlite_only
def test_phone_is_unreadable_in_the_database_file(tmp_path: Path) -> None:
    from cryptography.fernet import Fernet

    settings = _settings(tmp_path)
    manager = create_database_manager(settings)
    manager.init_db()
    with manager.session_factory() as db:
        db.add(Customer(name="Bia", phone="placeholder"))
        db.add(Conversation(session_id=f"wuzapi_{PHONE}", context_json={"whatsapp_sender_phone": PHONE}))
        db.commit()
    manager.dispose()
    # Banco antigo, com o telefone aberto
    with sqlite3.connect(tmp_path / "banco.db") as raw:
        raw.execute("UPDATE customers SET phone = ?", (PHONE,))
        raw.execute("UPDATE conversations SET context_json = ?", (json.dumps({"tel": PHONE}),))
    raw.close()
    assert PHONE.encode() in _file_bytes(tmp_path)

    manager = create_database_manager(settings)
    manager.init_db()
    assert PHONE.encode() not in _file_bytes(tmp_path)
    with manager.session_factory() as db:
        assert db.scalar(select(Customer).where(Customer.phone == PHONE)) is not None
        found = db.scalar(select(Conversation).where(Conversation.session_id == f"wuzapi_{PHONE}"))
        assert found is not None and found.context_json == {"tel": PHONE}
    manager.dispose()

    # Troca de chave: a busca exata continua funcionando depois de regravar
    rotated = _settings(tmp_path, data_encryption_keys=Fernet.generate_key().decode())
    manager = create_database_manager(rotated)
    with manager.session_factory() as db:
        assert db.scalar(select(Customer.phone)) == PHONE
        reencrypt_all_secrets(db, rotated)
        assert db.scalar(select(Customer).where(Customer.phone == PHONE)) is not None
    manager.dispose()

    # Quem tem so o arquivo, sem a chave, nao le
    thief = create_database_manager(_settings(tmp_path, secret_key="outra-chave-qualquer-com-32-caracteres"))
    with thief.session_factory() as db:
        assert db.scalar(select(Customer.phone)) is None
    thief.dispose()


def test_orders_are_found_by_the_full_phone(seeded_client: TestClient) -> None:
    with _db(seeded_client) as db:
        order = seed_verified_order(
            db, order_number="AX-TEL-1", customer_name="Bia", customer_phone=PHONE
        )
        db.commit()
        numbers = [row["order_number"] for row in list_orders(db, search="(11) 97777-6655")["items"]]
        assert order.order_number in numbers
        assert list_orders(db, search="97777")["items"] == []


# --- IA e WhatsApp -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message", ["Esqueci minha senha", "perdi meu autenticador", "não consigo entrar na conta", "não recebi o código do whatsapp"]
)
def test_ai_only_opens_a_ticket_for_lost_access(message: str) -> None:
    decision = classify_intent_deterministic(message)
    assert decision["intent"] == "account_access"
    assert decision["requires_human_handoff"] is True
    assert "Esqueci a senha" in decision["handoff_message"]


@pytest.mark.parametrize("message", ["quero trocar o whey", "perdi o prazo da troca", "não consigo escolher o sabor"])
def test_ordinary_messages_are_not_taken_as_lost_access(message: str) -> None:
    assert classify_intent_deterministic(message)["intent"] != "account_access"


def test_support_contact_is_saved_and_checked(seeded_client: TestClient) -> None:
    from app.exceptions import DomainValidationError
    from app.services.store_config_service import get_store_settings_snapshot, update_store_settings

    with _db(seeded_client) as db:
        update_store_settings(db, payload={"business_hours": {"support_phone": "(11) 3333-4444"}})
        assert get_store_settings_snapshot(db)["business_hours"]["support_phone"] == "(11) 3333-4444"
        with pytest.raises(DomainValidationError):
            update_store_settings(db, payload={"business_hours": {"support_phone": "123"}})


def test_panel_help_does_not_send_the_team_to_customer_service(seeded_client: TestClient) -> None:
    """No painel a ajuda fala com a equipe; o contato da loja so aparece para o cliente."""
    panel, store = seeded_client.get("/admin/login").text, seeded_client.get("/login").text
    assert "Fale com o responsável pelo sistema na sua empresa." in panel
    assert "Fale com a loja" not in panel and "aa-contact" not in panel
    assert "Fale com a loja" in store and "aa-contact" in store
    assert "Administrador:" not in store
