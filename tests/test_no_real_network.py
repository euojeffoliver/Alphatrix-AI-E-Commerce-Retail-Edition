"""Os testes ja mandaram avisos de verdade pelo WhatsApp da loja; isto impede que volte a acontecer."""

from __future__ import annotations

import httpx
import pytest

from app.config import Settings, get_settings


def test_tests_cannot_reach_the_whatsapp_running_on_this_machine() -> None:
    with pytest.raises(httpx.ConnectError):
        httpx.get("http://127.0.0.1:8080/session/status", timeout=2)


def test_tests_do_not_read_the_credentials_of_this_machine() -> None:
    assert Settings.model_config["env_file"] is None
    assert get_settings().wuzapi_user_token is None
