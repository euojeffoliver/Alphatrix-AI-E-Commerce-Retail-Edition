"""Instalacao do zero: entra sem SECRET_KEY no ambiente, e o CI esta onde o GitHub procura."""

from __future__ import annotations

from pathlib import Path
import time

from fastapi.testclient import TestClient
import pytest

from app.config import Settings, get_settings
from app.main import create_app
from app.services.totp_service import (
    compute_totp,
    consume_recovery_code,
    generate_recovery_codes,
    generate_totp_secret,
    verify_totp_code,
)
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_TOTP_SECRET,
    TEST_CUSTOMER_EMAIL,
    TEST_CUSTOMER_PASSWORD,
    TEST_CUSTOMER_TOTP_SECRET,
    login_admin_with_2fa,
    login_customer_with_2fa,
    seed_database,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_clean_environment_without_secret_key_passes_seeded_2fa_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reproduz clone limpo sem SECRET_KEY nem .env: seed e app devem compartilhar a mesma chave."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    get_settings.cache_clear()

    data_dir = tmp_path / "clean_clone"
    settings = Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        database_url=f"sqlite:///{data_dir / 'clean.db'}",
        redis_url=None,
        google_api_key=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        # Mesmo com get_settings() gerando outra chave efemera, login 2FA do admin e do cliente funciona.
        assert get_settings().secret_key.get_secret_value() != app.state.settings.secret_key.get_secret_value()
        assert login_admin_with_2fa(client).status_code == 200
        assert client.get("/api/v1/auth/admin-check").status_code == 200
        assert client.post("/api/v1/auth/logout").status_code == 200
        assert login_customer_with_2fa(client).status_code == 200
        assert client.get("/api/v1/auth/me").status_code == 200


def test_ci_workflow_in_github_actions_path_and_compose_validation_config() -> None:
    """Garante que o pipeline oficial reside em .github/workflows/ci.yml e valida compose sem .env.prod."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.exists(), "Workflow oficial deve estar em .github/workflows/ci.yml"
    ci_text = ci_path.read_text(encoding="utf-8")
    assert "env -u SECRET_KEY pytest -q" in ci_text
    assert "POSTGRES_PASSWORD=" in ci_text
    assert "docker compose -f deploy/docker-compose.prod.yml --env-file /tmp/.env.ci.check config -q" in ci_text
    assert "TEST_POSTGRES_URL:" in ci_text

    compose_text = (REPO_ROOT / "deploy" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "required: false" in compose_text
    assert "${POSTGRES_PASSWORD:?" in compose_text
    assert "${REDIS_PASSWORD:?" in compose_text


def test_2fa_accepts_with_and_without_hyphen_and_error_message_matches_behavior(
    seeded_client: TestClient,
) -> None:
    """Validacao TOTP/recuperacao ignora hifen e mensagem de erro reflete exatamente esse comportamento."""
    secret = generate_totp_secret()
    now_ts = int(time.time())
    code_plain = compute_totp(secret, for_time=now_ts)
    code_hyphen = f"{code_plain[:3]}-{code_plain[3:]}"

    ok_plain, step_plain = verify_totp_code(secret, code_plain, for_time=now_ts)
    ok_hyphen, step_hyphen = verify_totp_code(secret, code_hyphen, for_time=now_ts)
    assert ok_plain is True and step_plain is not None
    assert ok_hyphen is True and step_hyphen == step_plain

    plain_recovery, hashed_recovery = generate_recovery_codes(count=2)
    ok_rec_hyphen, remaining = consume_recovery_code(plain_recovery[0], hashed_recovery)
    assert ok_rec_hyphen is True
    ok_rec_plain, remaining2 = consume_recovery_code(plain_recovery[1].replace("-", ""), remaining)
    assert ok_rec_plain is True
    assert remaining2 == []

    # Verifica comportamento real na API HTTP (com e sem hifen) + erro coerente.
    login_cust = seeded_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_CUSTOMER_EMAIL, "password": TEST_CUSTOMER_PASSWORD},
    )
    assert login_cust.status_code == 200
    ch_cust = login_cust.json()["challenge_token"]

    bad_resp = seeded_client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": ch_cust, "code": "999999"},
    )
    assert bad_resp.status_code == 401
    err_msg = bad_resp.json()["error"]["message"]
    assert "com ou sem hífen" in err_msg
    assert "Adicione o hífen" not in err_msg

    # Codigo sem hifen funciona no endpoint de login/2fa
    valid_cust = compute_totp(TEST_CUSTOMER_TOTP_SECRET, for_time=now_ts)
    ok_plain_http = seeded_client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": ch_cust, "code": valid_cust},
    )
    assert ok_plain_http.status_code == 200
    seeded_client.post("/api/v1/auth/logout")

    # Codigo com hifen tambem funciona no endpoint de login/2fa
    login_adm = seeded_client.post(
        "/api/v1/auth/login",
        json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
    )
    assert login_adm.status_code == 200
    valid_adm = compute_totp(TEST_ADMIN_TOTP_SECRET, for_time=now_ts)
    ok_hyphen_http = seeded_client.post(
        "/api/v1/auth/2fa/verify",
        json={
            "challenge_token": login_adm.json()["challenge_token"],
            "code": f"{valid_adm[:3]}-{valid_adm[3:]}",
        },
    )
    assert ok_hyphen_http.status_code == 200
