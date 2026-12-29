"""So quem instalou a loja cria o primeiro administrador."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.database.models import User
from app.main import create_app
from tests.seed_fixtures import TEST_ADMIN_PASSWORD, TEST_SETUP_CODE

URL = "/api/v1/auth/setup-admin"
OWNER = {"full_name": "Dono da Loja", "email": "dono@alphatrix.local", "password": TEST_ADMIN_PASSWORD}


def _settings(base: Settings, **changes: Any) -> Settings:
    return Settings(_env_file=None, **{**base.model_dump(), **changes})


def _users(client: TestClient) -> int:
    with client.app.state.db_manager.session_factory() as db:
        return db.scalar(select(func.count(User.id)))


@pytest.mark.parametrize("changes", [{"app_env": "production"}, {"public_base_url": "https://loja.example.com"}])
def test_shop_on_the_internet_needs_the_code(test_settings: Settings, changes: dict[str, Any]) -> None:
    settings = _settings(test_settings, admin_setup_code=TEST_SETUP_CODE, **changes)
    with TestClient(create_app(settings)) as client:
        assert 'id="reg-setup-code"' in client.get("/admin/login").text
        for wrong in ({}, {"setup_code": ""}, {"setup_code": "ABCD-ABCD-ABCD"}, {"setup_code": TEST_SETUP_CODE[:-1]}):
            refused = client.post(URL, json={**OWNER, **wrong})
            assert refused.status_code == 403
            assert "Código de instalação incorreto" in refused.json()["error"]["message"]
            assert TEST_SETUP_CODE not in refused.text
        assert _users(client) == 0
        # Quem digita sem os tracos ou em minusculas tambem entra
        typed = f" {TEST_SETUP_CODE.replace('-', ' ').lower()} "
        assert client.post(URL, json={**OWNER, "setup_code": typed}).status_code == 201
        page = client.get("/admin/login").text
        assert "reg-setup-code" not in page and TEST_SETUP_CODE not in page
        again = client.post(URL, json={**OWNER, "email": "outro@alphatrix.local", "setup_code": TEST_SETUP_CODE})
        assert again.status_code == 403 and "já concluída" in again.json()["error"]["message"]
        assert _users(client) == 1


@pytest.mark.parametrize("code", [None, "", "curto-123"])
def test_production_without_a_good_code_stays_closed(test_settings: Settings, code: str | None) -> None:
    with TestClient(create_app(_settings(test_settings, app_env="production", admin_setup_code=code))) as client:
        for typed in ("", code or "qualquer"):
            refused = client.post(URL, json={**OWNER, "setup_code": typed})
            assert refused.status_code == 403 and "bloqueada" in refused.json()["error"]["message"]
        assert _users(client) == 0


def test_local_copy_does_not_ask_for_the_code(test_settings: Settings) -> None:
    with TestClient(create_app(_settings(test_settings, app_env="development", admin_setup_code=""))) as client:
        assert "reg-setup-code" not in client.get("/admin/login").text
        assert client.post(URL, json=OWNER).status_code == 201
