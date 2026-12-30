"""Testes isolados de recuperação break-glass do admin, QR Code TOTP e botões de códigos."""

from __future__ import annotations

import base64
import os
import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.database.models import Product, User
from app.services.totp_service import compute_totp
from scripts.recover_admin import (
    ensure_persistent_secret_key,
    list_accounts,
    main as recover_cli_main,
    recover_admin_account,
)
from tests.seed_fixtures import ADMIN_LOGIN_PAYLOAD, TEST_ADMIN_EMAIL


def test_google_authenticator_qr_and_breakglass_recovery(
    seeded_client: TestClient,
    test_settings: Settings,
) -> None:
    """Reset de 2FA/senha no terminal mantém catálogo, gera novo QR Code real e valida TOTP."""
    with seeded_client.app.state.db_manager.session_factory() as db:
        initial_products = db.scalar(select(func.count(Product.id))) or 0
        initial_users = db.scalar(select(func.count(User.id))) or 0
    assert initial_products > 0
    assert initial_users >= 2

    # Admin já verificado não recebe QR Code no login comum
    pre_login = seeded_client.post("/api/v1/auth/login", json=ADMIN_LOGIN_PAYLOAD)
    assert pre_login.status_code == 200
    pre_data = pre_login.json()
    assert pre_data["requires_2fa"] is True
    assert pre_data["enrollment_required"] is False
    assert pre_data["totp_qr_data_uri"] is None

    new_password = f"Rec!{secrets.token_hex(6)}9"
    result = recover_admin_account(
        settings=test_settings,
        reset_2fa=True,
        reset_password=True,
        new_password=new_password,
    )
    assert result.email == TEST_ADMIN_EMAIL
    assert result.reset_2fa_applied is True
    assert result.reset_password_applied is True

    # Senha antiga deve ser rejeitada após redefinição
    old_pw_resp = seeded_client.post("/api/v1/auth/login", json=ADMIN_LOGIN_PAYLOAD)
    assert old_pw_resp.status_code == 401

    # Novo login deve abrir fluxo de enrollment com QR real (RFC 6238) + 8 códigos únicos
    new_pw_resp = seeded_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": new_password},
    )
    assert new_pw_resp.status_code == 200
    enroll_data = new_pw_resp.json()
    assert enroll_data["requires_2fa"] is True
    assert enroll_data["enrollment_required"] is True

    qr_uri = enroll_data["totp_qr_data_uri"]
    assert isinstance(qr_uri, str)
    assert qr_uri.startswith("data:image/svg+xml;base64,")
    svg_xml = base64.b64decode(qr_uri.split(",", 1)[1]).decode("utf-8")
    assert "<svg" in svg_xml

    otpauth_uri = enroll_data["otpauth_uri"]
    assert isinstance(otpauth_uri, str)
    assert otpauth_uri.startswith("otpauth://totp/")
    assert "algorithm=SHA1" in otpauth_uri
    assert "digits=6" in otpauth_uri
    assert "period=30" in otpauth_uri
    assert len(enroll_data["recovery_codes"]) == 8

    # Validação com código TOTP de 6 dígitos calculado a partir da chave manual
    totp_code = compute_totp(enroll_data["totp_manual_secret"])
    verify_resp = seeded_client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": enroll_data["challenge_token"], "code": totp_code},
    )
    assert verify_resp.status_code == 200
    verified = verify_resp.json()
    assert verified["requires_2fa"] is False
    assert verified["user"]["totp_verified"] is True
    assert verified["user"]["role"] == "admin"

    # Próximo login volta ao estado protegido (sem expor novo QR novamente)
    after_login = seeded_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": new_password},
    )
    assert after_login.status_code == 200
    assert after_login.json()["enrollment_required"] is False

    # Banco comercial permanece preservado
    with seeded_client.app.state.db_manager.session_factory() as db:
        assert (db.scalar(select(func.count(Product.id))) or 0) == initial_products
        assert (db.scalar(select(func.count(User.id))) or 0) == initial_users


def test_recover_admin_validation_listing_and_env_secret_persistence(
    seeded_client: TestClient,
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    """Valida regras de senha na recuperação, listagem segura e persistência do SECRET_KEY."""
    accounts = list_accounts(test_settings)
    assert any(acc.email == TEST_ADMIN_EMAIL and acc.role == "admin" for acc in accounts)

    with pytest.raises(ValueError, match="ao menos"):
        recover_admin_account(settings=test_settings)

    with pytest.raises(ValueError):
        recover_admin_account(
            settings=test_settings,
            reset_password=True,
            new_password="123",
        )

    with pytest.raises(ValueError, match="Nenhuma conta"):
        recover_admin_account(
            settings=test_settings,
            email="inexistente@alphatrix.local",
            reset_2fa=True,
        )

    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_KEY=change-me-on-deploy\nAPP_ENV=development\n", encoding="utf-8")
    assert ensure_persistent_secret_key(env_file) is True
    first_content = env_file.read_text(encoding="utf-8")
    assert "SECRET_KEY=change-me-on-deploy" not in first_content
    assert "SECRET_KEY=" in first_content
    assert "APP_ENV=development" in first_content

    # Chamada repetida não sobrescreve a chave real já gravada
    assert ensure_persistent_secret_key(env_file) is False
    assert env_file.read_text(encoding="utf-8") == first_content

    # CLI retorna código 1 sem argumentos válidos
    assert recover_cli_main([]) == 1


def test_2fa_ui_exposes_qr_and_download_txt_without_plain_codes(client: TestClient) -> None:
    """Telas 2FA mostram apenas QR Code e download .txt, sem expor chaves ou codigos na tela."""
    admin_html = client.get("/admin/login").text
    assert "auth-2fa-qr" in admin_html
    assert "auth-2fa-download-codes-btn" in admin_html
    assert "admin-2fa-secret" not in admin_html
    assert "admin-2fa-recovery-list" not in admin_html
    assert "admin-2fa-copy-codes-btn" not in admin_html
    assert "/static/js/account_access.js?v=" in admin_html

    store_html = client.get("/login").text
    assert "auth-2fa-qr" in store_html
    assert "auth-2fa-download-codes-btn" in store_html
    assert "auth-2fa-secret" not in store_html
    assert "auth-2fa-recovery-list" not in store_html
    assert "auth-2fa-copy-codes-btn" not in store_html
    assert "/static/js/store.js?v=" in store_html


def test_public_login_does_not_teach_how_access_is_recovered(client: TestClient) -> None:
    """Quem nao entrou nao aprende o caminho de recuperacao de funcionario nem de administrador."""
    for page in ("/admin/login", "/login"):
        html = client.get(page).text
        assert "Não conseguiu entrar?" in html
        for hint in ("no lugar da senha", "no lugar do código", "Funcionário:", "Administrador:", "no servidor"):
            assert hint not in html, (page, hint)


@pytest.mark.parametrize(("store_is_on", "stopped"), [(True, 0), (False, 1)])
def test_recovery_turns_the_database_on_and_leaves_it_as_it_was(
    test_settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store_is_on: bool, stopped: int
) -> None:
    from scripts import recover_admin as script

    calls: list[str] = []
    monkeypatch.setattr(script, "ensure_persistent_secret_key", lambda: False)
    fake = lambda: test_settings  # noqa: E731
    fake.cache_clear = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setattr(script, "get_settings", fake)
    monkeypatch.setattr(script.local_postgres, "CLUSTER", tmp_path)
    monkeypatch.setattr(script.local_postgres, "is_running", lambda: store_is_on)
    monkeypatch.setattr(script.local_postgres, "start_for", lambda _url: calls.append("start") or True)
    monkeypatch.setattr(script.local_postgres, "stop", lambda: calls.append("stop"))
    assert script.main(["--list"]) == 0
    assert calls == ["start"] + ["stop"] * stopped


EXAMPLE_KEY = "change-me-in-production-use-a-long-random-secret"


def _cloned_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """O .env recem-copiado do exemplo, ja lido pelo app.config como acontece ao ligar."""
    from scripts import recover_admin

    env = tmp_path / ".env"
    env.write_text(f'SECRET_KEY="{EXAMPLE_KEY}"\n', encoding="utf-8")
    monkeypatch.setenv("SECRET_KEY", EXAMPLE_KEY)
    monkeypatch.setattr(recover_admin, "BASE_DIR", tmp_path)
    monkeypatch.setattr(recover_admin, "STORE_FILE", tmp_path / "alphatrix.db")
    return env


def test_first_start_already_uses_the_key_saved_in_the_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _cloned_project(tmp_path, monkeypatch)
    assert ensure_persistent_secret_key() is True
    assert os.environ["SECRET_KEY"] != EXAMPLE_KEY
    assert env.read_text(encoding="utf-8") == f"SECRET_KEY={os.environ['SECRET_KEY']}\n"


def test_copying_the_example_again_does_not_lock_the_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts import recover_admin, start_server

    env = _cloned_project(tmp_path, monkeypatch)
    before = env.read_text(encoding="utf-8")
    (tmp_path / "alphatrix.db").write_bytes(b"banco com dados")
    monkeypatch.setattr(start_server, "is_port_open", lambda *_args: False)

    assert start_server.main([]) == 1
    assert recover_admin.main(["--list"]) == 3
    printed = capsys.readouterr()
    assert "Já existe um banco" in printed.out and "Já existe um banco" in printed.err
    assert env.read_text(encoding="utf-8") == before
