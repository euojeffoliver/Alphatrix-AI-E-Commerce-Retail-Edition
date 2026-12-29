"""Carencia de 24h, alerta ao dono, renovacao de token, chave propria e isolamento entre lojas."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from app.config import Settings
from app.core.encryption_keys import reencrypt_all_secrets
from app.database.base import utc_now
from app.database.models import (
    AuditLog,
    MercadoPagoAccountChange,
    MercadoPagoConnection,
    MercadoPagoOAuthState,
    User,
)
from app.exceptions import AuthorizationError, DomainValidationError
from app.main import create_app
from app.services import mercadopago_account as account
from app.services import mercadopago_connection, mercadopago_service as mp
from app.services import owner_alerts
from app.services.security import decrypt_secret, encrypt_secret, hash_password
from tests.test_admin_orders import fresh_code
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    login_admin_with_2fa,
    seed_database,
    unlock_mercadopago,
)

API = "/api/v1/admin/integrations/mercadopago"
CANCEL = "/pagamentos/cancelar-troca"


class Shop:
    """Loja que recebe na conta 501. `seller` e a conta que o Mercado Pago falso autoriza."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.app = client.app
        self.settings: Settings = client.app.state.settings
        self.seller = "666"
        self.emails: list[tuple[str, str]] = []
        self.smtp_down = False
        self.requests: list[tuple[str, dict]] = []

    def db(self):
        return self.app.state.db_manager.session_factory()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.url.path, body))
        if request.url.path == "/oauth/token":
            return httpx.Response(
                200,
                json={
                    "access_token": f"APP_USR-{self.seller}",
                    "refresh_token": "TG-novo",
                    "user_id": int(self.seller),
                    "live_mode": True,
                },
            )
        return httpx.Response(200, json={"id": int(self.seller), "nickname": f"LOJA_{self.seller}"})

    def connect(self, seller: str) -> httpx.Response:
        self.seller = seller
        url = self.client.get(f"{API}/authorize?sandbox=false").json()["authorize_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
        response = self.client.get(f"{API}/callback", params={"code": "codigo", "state": state})
        assert response.status_code == 200, response.text
        return response

    def receiver(self) -> str | None:
        with self.db() as db:
            conn = mp.get_active_mp_connection(db)
            return conn.mp_user_id if conn else None

    def change(self) -> MercadoPagoAccountChange:
        with self.db() as db:
            return db.scalars(
                select(MercadoPagoAccountChange).order_by(MercadoPagoAccountChange.id.desc())
            ).first()

    def finish_hold(self) -> bool:
        with self.db() as db:
            account.get_pending_change(db).effective_at = utc_now() - timedelta(seconds=1)
            db.commit()
            return account.apply_due_account_change(db, self.settings)


@pytest.fixture()
def shop(seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shop]:
    shop = Shop(seeded_client)
    settings = shop.settings
    settings.mercadopago_client_id = "app-teste"
    settings.mercadopago_client_secret = SecretStr("segredo-teste")
    settings.payment_owner_email = "dono@example.com"
    settings.smtp_host = "smtp.example.com"
    settings.smtp_from = "loja@example.com"
    shop.app.state.mercadopago_http_transport = httpx.MockTransport(shop.handler)

    def fake_send(_settings: Settings, *, to: str, subject: str, body: str) -> None:
        if shop.smtp_down:
            raise OSError("smtp fora do ar")
        shop.emails.append((subject, body))

    monkeypatch.setattr(owner_alerts, "_send_email", fake_send)
    with shop.db() as db:
        db.add(
            MercadoPagoConnection(
                connection_mode="production_token",
                mp_user_id="501",
                collector_nickname="LOJA_501",
                sandbox_enabled=False,
                access_token_enc=encrypt_secret("APP_USR-501", settings),
                webhook_secret_enc=encrypt_secret("assinatura-501", settings),
            )
        )
        db.commit()
    login_admin_with_2fa(seeded_client)
    unlock_mercadopago(seeded_client)
    yield shop


def test_new_account_waits_24h_and_owner_is_alerted(shop: Shop) -> None:
    body = shop.connect("666").json()
    assert body["pending_change"]["new_account"] == "LOJA_666 (ID 666)"
    assert shop.receiver() == "501"
    remaining = account.as_utc(shop.change().effective_at) - utc_now()
    assert timedelta(hours=23, minutes=59) < remaining <= timedelta(hours=24)

    subject, text = shop.emails[-1]
    assert "URGENTE" in subject
    assert "LOJA_501" in text and "LOJA_666" in text and TEST_ADMIN_EMAIL in text
    assert "APP_USR" not in text

    with shop.db() as db:
        assert account.apply_due_account_change(db, shop.settings) is False
    assert shop.receiver() == "501"

    assert shop.finish_hold() is True
    assert shop.receiver() == "666"
    with shop.db() as db:
        logs = {log.action: log for log in db.scalars(select(AuditLog))}
        requested = logs["mercadopago.account_change_requested"]
        assert requested.ip_address and requested.request_id
        assert requested.before_json["mp_user_id"] == "501"
        assert logs["mercadopago.account_change_applied"].after_json["mp_user_id"] == "666"
        assert "APP_USR" not in str([(log.before_json, log.after_json) for log in logs.values()])


def test_same_account_moves_to_oauth_at_once_and_closes_token_form(shop: Shop) -> None:
    assert shop.client.get("/api/v1/admin/integrations/status").json()["mercadopago"][
        "should_reconnect_with_oauth"
    ]
    body = shop.connect("501").json()
    assert body["pending_change"] is None
    assert body["connection_mode"] == "oauth_production"
    assert body["manual_token_allowed"] is False
    assert shop.change() is None

    blocked = shop.client.post(
        f"{API}/connect-token", json={"access_token": "APP_USR-atacante", "code": fresh_code(shop)}
    )
    assert blocked.status_code == 422
    assert shop.client.get("/conectar-pagamentos").status_code == 404
    # Avisos de pagamentos abertos antes da migracao continuam aceitos
    with shop.db() as db:
        assert "assinatura-501" in mp.resolve_webhook_secrets(db, shop.settings)


def test_disconnect_or_settings_do_not_skip_the_hold(shop: Shop) -> None:
    assert shop.client.post(f"{API}/disconnect").status_code == 200
    assert "desconectada" in shop.emails[-1][0]
    assert shop.connect("666").json()["pending_change"] is not None
    assert shop.receiver() is None
    # A conta que ja era da loja volta na hora
    assert shop.connect("501").json()["connected"] is True
    assert shop.receiver() == "501"


def test_pasted_token_of_another_account_also_waits(shop: Shop) -> None:
    response = shop.client.post(
        f"{API}/connect-token",
        json={
            "access_token": "APP_USR-atacante",
            "webhook_secret": "assinatura-falsa",
            "code": fresh_code(shop),
        },
    )
    assert response.json()["pending_change"] is not None
    assert shop.receiver() == "501"
    with shop.db() as db:
        assert "assinatura-falsa" not in mp.resolve_webhook_secrets(db, shop.settings)


def test_owner_cancels_from_email_without_login(shop: Shop) -> None:
    shop.connect("666")
    url = urlparse(re.search(r"https?://\S+", shop.emails[-1][1]).group())
    token = parse_qs(url.query)["token"][0]
    assert url.path == CANCEL
    shop.client.cookies.clear()

    page = shop.client.get(CANCEL, params={"token": token})
    assert 'data-change-state="confirm"' in page.text
    assert shop.change().status == "pending"  # abrir o link nao cancela

    assert shop.client.post(CANCEL, data={"token": token[:-2] + "xx"}).status_code == 404
    cross_site = shop.client.post(
        CANCEL, data={"token": token}, headers={"Origin": "https://malicioso.example"}
    )
    assert cross_site.status_code == 403
    assert shop.change().status == "pending"

    done = shop.client.post(CANCEL, data={"token": token})
    assert 'data-change-state="cancelled"' in done.text
    assert 'data-change-state="cancelled"' in shop.client.post(CANCEL, data={"token": token}).text
    assert shop.receiver() == "501"
    with shop.db() as db:
        dead = db.get(MercadoPagoConnection, shop.change().new_connection_id)
        assert dead.access_token_enc == ""
        assert account.apply_due_account_change(db, shop.settings) is False


def test_admin_cancels_and_anonymous_cannot(shop: Shop) -> None:
    shop.connect("666")
    cookies = dict(shop.client.cookies)
    shop.client.cookies.clear()
    assert shop.client.post(f"{API}/account-change/cancel").status_code == 401
    shop.client.cookies.update(cookies)
    assert shop.client.post(f"{API}/account-change/cancel").json()["pending_change"] is None
    assert shop.client.post(f"{API}/account-change/cancel").status_code == 404


def test_hold_only_counts_after_the_owner_alert_is_sent(shop: Shop) -> None:
    shop.smtp_down = True
    assert shop.connect("666").json()["pending_change"]["waiting_owner_alert"] is True
    assert shop.finish_hold() is False
    assert shop.receiver() == "501"

    shop.smtp_down = False
    with shop.db() as db:
        account.get_pending_change(db).owner_alert_attempted_at = utc_now() - timedelta(minutes=6)
        db.commit()
        account.apply_due_account_change(db, shop.settings)
    change = shop.change()
    assert change.owner_notified_at is not None
    assert account.as_utc(change.effective_at) - utc_now() > timedelta(hours=23)


def test_change_dies_if_requester_password_changes(shop: Shop) -> None:
    shop.connect("666")
    with shop.db() as db:
        db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL)).password_hash = hash_password(
            "Nova!senha123"
        )
        db.commit()
    assert shop.finish_hold() is False
    assert shop.change().status == "cancelled"
    assert shop.receiver() == "501"


def test_new_request_replaces_the_previous_and_restarts_the_clock(shop: Shop) -> None:
    shop.connect("666")
    first = shop.change().id
    shop.connect("777")
    with shop.db() as db:
        old = db.get(MercadoPagoAccountChange, first)
        assert old.status == "superseded"
        assert db.get(MercadoPagoConnection, old.new_connection_id).access_token_enc == ""
    assert shop.finish_hold() is True
    assert shop.receiver() == "777"


def test_production_refuses_change_when_owner_cannot_be_alerted(shop: Shop) -> None:
    shop.settings.app_env = "production"
    shop.settings.smtp_host = None
    conn = MercadoPagoConnection(
        connection_mode="oauth_production",
        mp_user_id="666",
        access_token_enc=encrypt_secret("APP_USR-666", shop.settings),
    )
    with shop.db() as db:
        admin = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
        with pytest.raises(DomainValidationError, match="dono da loja"):
            account.install_connection(
                db, shop.settings, conn, admin_user=admin, action="teste", after_data={}
            )
    assert shop.receiver() == "501"


def test_orders_paid_to_the_previous_account_are_still_found(shop: Shop) -> None:
    shop.connect("666")
    shop.finish_hold()

    def api(request: httpx.Request) -> httpx.Response:
        if request.headers["Authorization"] == "Bearer APP_USR-501":
            return httpx.Response(200, json={"id": 1, "collector_id": 501})
        return httpx.Response(404, json={})

    with shop.db() as db:
        payment, conn = mp._fetch_payment(
            db, shop.settings, "1", seller_hint=None, transport=httpx.MockTransport(api)
        )
        assert conn.mp_user_id == "501"
        assert payment["collector_id"] == 501


def _run_hourly(shop: Shop, monkeypatch: pytest.MonkeyPatch, transport: httpx.BaseTransport) -> None:
    monkeypatch.setattr(mercadopago_connection, "_LAST_HOURLY_MAINTENANCE", -7200.0)
    with shop.db() as db:
        mercadopago_connection.run_mercadopago_maintenance(db, shop.settings, transport=transport)


def test_token_is_renewed_ahead_of_time_and_failure_warns_once(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop.connect("501")
    with shop.db() as db:
        mp.get_active_mp_connection(db).token_expires_at = utc_now() + timedelta(days=10)
        db.commit()
    shop.emails.clear()
    broken = httpx.MockTransport(lambda _r: httpx.Response(400, json={"error": "invalid_grant"}))
    _run_hourly(shop, monkeypatch, broken)
    _run_hourly(shop, monkeypatch, broken)
    assert [subject for subject, _ in shop.emails] == ["Reconecte o Mercado Pago da loja"]
    with shop.db() as db:
        conn = mp.get_active_mp_connection(db)
        assert decrypt_secret(conn.access_token_enc, shop.settings) == "APP_USR-501"

    renewed = httpx.MockTransport(
        lambda _r: httpx.Response(200, json={"access_token": "APP_USR-novo", "refresh_token": "TG-2"})
    )
    _run_hourly(shop, monkeypatch, renewed)
    with shop.db() as db:
        conn = mp.get_active_mp_connection(db)
        assert decrypt_secret(conn.access_token_enc, shop.settings) == "APP_USR-novo"
        assert decrypt_secret(conn.refresh_token_enc, shop.settings) == "TG-2"
        assert conn.last_error is None


def test_replaced_credentials_are_erased_after_90_days(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop.connect("501")
    with shop.db() as db:
        old = db.scalar(select(MercadoPagoConnection).where(MercadoPagoConnection.is_active.is_(False)))
        old.updated_at = utc_now() - timedelta(days=91)
        db.commit()
        old_id = old.id
    _run_hourly(shop, monkeypatch, httpx.MockTransport(shop.handler))
    with shop.db() as db:
        assert db.get(MercadoPagoConnection, old_id).access_token_enc == ""
        assert mp.get_active_mp_connection(db).access_token_enc != ""


def test_oauth_state_lives_on_the_server_and_expires(shop: Shop) -> None:
    url = shop.client.get(f"{API}/authorize?sandbox=true").json()["authorize_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    with shop.db() as db:
        row = db.scalar(select(MercadoPagoOAuthState))
        assert state not in (row.state_hash, row.code_verifier_enc)
        row.expires_at = utc_now() - timedelta(seconds=1)
        db.commit()
    expired = shop.client.get(f"{API}/callback", params={"code": "c", "state": state})
    assert expired.status_code == 403
    assert not [path for path, _ in shop.requests if path == "/oauth/token"]


def _other_store(tmp_path: Path, secret_key: str) -> TestClient:
    settings = Settings(
        _env_file=None,
        app_env="testing",
        secret_key=secret_key,
        database_url=f"sqlite:///{tmp_path / 'outra_loja.db'}",
        redis_url=None,
        data_dir=tmp_path,
        documents_dir=tmp_path / "documents",
        vector_store_dir=tmp_path / "vector",
        uploads_dir=tmp_path / "uploads",
        mercadopago_client_id="app-b",
        mercadopago_client_secret=SecretStr("segredo-b"),
        mercadopago_webhook_secret=SecretStr("assinatura-loja-b"),
    )
    return TestClient(create_app(settings))


def test_nothing_from_one_store_works_in_another(shop: Shop, tmp_path: Path) -> None:
    """Cada cliente tem servidor e banco proprios: sessao, state e link de uma loja nao valem na outra."""
    url = shop.client.get(f"{API}/authorize").json()["authorize_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    shop.connect("666")
    cancel_token = parse_qs(
        urlparse(re.search(r"https?://\S+", shop.emails[-1][1]).group()).query
    )["token"][0]

    with _other_store(tmp_path, "chave-exclusiva-da-loja-b-0123456789") as other:
        with other.app.state.db_manager.session_factory() as db:
            seed_database(db, settings=other.app.state.settings)
        for name, value in shop.client.cookies.items():
            other.cookies.set(name, value)
        assert other.get(f"{API}/authorize").status_code == 401
        assert other.get("/api/v1/admin/integrations/status").status_code == 401
        other.cookies.clear()
        assert other.get(CANCEL, params={"token": cancel_token}).status_code == 404

        login_admin_with_2fa(other)
        assert (
            other.get(f"{API}/callback", params={"code": "c", "state": state}).status_code == 403
        )
        with other.app.state.db_manager.session_factory() as db:
            assert mp.get_active_mp_connection(db) is None
            assert mp.resolve_webhook_secrets(db, other.app.state.settings) == ["assinatura-loja-b"]


def test_state_is_rejected_elsewhere_even_with_a_reused_secret_key(shop: Shop, tmp_path: Path) -> None:
    url = shop.client.get(f"{API}/authorize").json()["authorize_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    with _other_store(tmp_path, shop.settings.secret_key.get_secret_value()) as other:
        with other.app.state.db_manager.session_factory() as db:
            with pytest.raises(AuthorizationError):
                account.consume_oauth_state(db, state=state, user_id=1, session_jti="x")


def test_dedicated_key_replaces_secret_key_and_rotates(shop: Shop) -> None:
    old_key, new_key = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    settings = shop.settings
    with shop.db() as db:
        for keys in (old_key, f"{new_key}\n{old_key}"):
            settings.data_encryption_keys = SecretStr(keys)
            assert reencrypt_all_secrets(db, settings)["mercadopago_connections.access_token_enc"] == 1
        settings.data_encryption_keys = SecretStr(new_key)
        # Trocar o SECRET_KEY deixou de afetar o banco
        settings.secret_key = SecretStr("outra-chave-de-sessao-0123456789abcdef")
        conn = mp.get_active_mp_connection(db)
        assert decrypt_secret(conn.access_token_enc, settings) == "APP_USR-501"

        settings.data_encryption_keys = SecretStr(old_key)
        stored = conn.access_token_enc
        with pytest.raises(RuntimeError, match="Nada foi alterado"):
            reencrypt_all_secrets(db, settings)
        db.refresh(conn)
        assert conn.access_token_enc == stored


def test_key_file_is_validated_without_leaking_the_key(tmp_path: Path) -> None:
    key_file = tmp_path / "keys"
    key_file.write_text(f"{Fernet.generate_key().decode()}\n")
    assert len(Settings(_env_file=None, data_encryption_keys_file=key_file).data_encryption_key_list) == 1
    with pytest.raises(ValidationError, match="Não foi possível ler"):
        Settings(_env_file=None, data_encryption_keys_file=tmp_path / "ausente")
    key_file.write_text("chave-invalida-secreta")
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None, data_encryption_keys_file=key_file)
    assert "chave-invalida-secreta" not in str(error.value)


def test_status_never_exposes_credentials(shop: Shop) -> None:
    text = shop.client.get("/api/v1/admin/integrations/status").text
    text += shop.client.get("/admin").text
    for secret in ("APP_USR-501", "R-501", "assinatura-501", "segredo-teste"):
        assert secret not in text


def test_owner_email_always_uses_tls(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, *_args: object, **_kwargs: object) -> None: ...
        def __enter__(self) -> FakeSMTP:
            return self
        def __exit__(self, *_args: object) -> None: ...
        def starttls(self, *, context: object) -> None:
            calls.append("starttls")
        def login(self, *_args: object) -> None:
            calls.append("login")
        def send_message(self, message: object) -> None:
            calls.append(str(message["To"]))

    monkeypatch.setattr(owner_alerts.smtplib, "SMTP", FakeSMTP)
    settings = Settings(
        _env_file=None,
        payment_owner_email="dono@example.com",
        smtp_host="smtp.example.com",
        smtp_username="loja@example.com",
        smtp_password=SecretStr("senha"),
    )
    owner_alerts._send_email(settings, to="dono@example.com", subject="Teste", body="Corpo")
    assert calls == ["starttls", "login", "dono@example.com"]
