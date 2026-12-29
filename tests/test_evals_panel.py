"""Avaliacao pelo painel: so admin com codigo comeca, a chave nao vaza e o gasto entra na conta da loja."""

from __future__ import annotations

from collections.abc import Iterator
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
import httpx2
from pydantic import SecretStr
import pytest

from app.database.models import AIUsageEvent
from app.evals import panel, progress, run
from tests.seed_fixtures import get_admin_totp_code, login_admin_with_2fa, login_customer_with_2fa
from tests.test_ai_models import KEYS, FakeProviders

API = "/api/v1/admin/ai/evals"
MODEL = {"provider": "groq", "model": "openai/gpt-oss-20b"}


class Finished:
    returncode = 0

    def poll(self) -> int:
        return 0


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, Any]]]:
    """Guarda o que seria executado, sem abrir outro processo."""
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake(command: list[str], given: str, _log: Path) -> Finished:
        calls.append((command, json.loads(given)))
        return Finished()

    monkeypatch.setattr(panel, "_launch", fake)
    monkeypatch.setattr(panel, "_watch", lambda *_args: None)
    return calls


@pytest.fixture
def admin(seeded_client: TestClient) -> Iterator[TestClient]:
    seeded_client.app.state.settings.groq_api_key = SecretStr(KEYS["groq"])  # type: ignore[attr-defined]
    login_admin_with_2fa(seeded_client)
    yield seeded_client


def folder_of(client: TestClient) -> Path:
    return panel.folder_of(client.app.state.settings)  # type: ignore[attr-defined]


def begin(client: TestClient, **changes: Any) -> Any:
    return client.post(API, json={"models": [MODEL], "code": get_admin_totp_code(step_offset=1), **changes})


def test_only_admin_with_a_code_starts(seeded_client: TestClient, launched: list[Any]) -> None:
    assert seeded_client.get(API).status_code == 401
    login_customer_with_2fa(seeded_client)
    assert seeded_client.get(API).status_code == 403
    assert begin(seeded_client).status_code == 403
    assert launched == []


def test_wrong_code_or_missing_key_spends_nothing(admin: TestClient, launched: list[Any]) -> None:
    assert begin(admin, code="000000").status_code == 401
    assert "Conecte a chave" in begin(admin, models=[{"provider": "openai", "model": "gpt-6-luna"}]).text
    assert begin(admin, models=[MODEL] * 4).status_code == 422
    assert launched == []


def test_key_goes_only_through_stdin_and_two_clicks_start_once(admin: TestClient, launched: list[Any]) -> None:
    before = admin.get(API).json()
    assert before["state"] is None and [p["id"] for p in before["providers"]] == ["groq"]
    assert before["sizes"]["full"]["forecast"]["free"]["groq:openai/gpt-oss-20b"]["over_free_day"] is True
    assert before["sizes"]["quick"]["forecast"]["free"]["groq:openai/gpt-oss-20b"]["over_free_day"] is False
    started = begin(admin)
    assert started.status_code == 202 and started.json()["state"]["status"] == "running"
    assert "Já existe uma avaliação" in begin(admin).text
    [(command, given)] = launched
    assert given["keys"] == {"groq": KEYS["groq"]}
    assert KEYS["groq"] not in " ".join(command) + started.text
    assert KEYS["groq"] not in "".join(p.read_text() for p in folder_of(admin).iterdir())
    assert admin.post(f"{API}/stop").status_code == 200
    assert (folder_of(admin) / progress.STOP).exists()


def test_other_process_gets_the_keys_without_the_store_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WUZAPI_USER_TOKEN", "token-de-verdade")
    script = "import os,sys; print(sys.stdin.read(), os.environ.get('WUZAPI_USER_TOKEN'))"
    process = panel._launch([sys.executable, "-c", script], "chave", tmp_path / "log")
    assert process.wait(timeout=20) == 0
    assert (tmp_path / "log").read_text().split() == ["chave", "None"]


def test_whole_run_reaches_the_screen_and_the_store_bill(
    admin: TestClient, launched: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    begin(admin, paid_plan=True)
    [(command, given)] = launched
    fake = FakeProviders()
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", lambda t, r: fake.handle(t, r))
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr(run, "load_keys", lambda: pytest.fail("no painel a chave vem pela entrada padrão"))
    monkeypatch.setattr(run, "QUICK_CASES", 2)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(given)))
    run.main(command[3:])
    data = admin.get(API).json()
    assert data["state"]["status"] == "done" and data["state"]["done"] == 4
    [item] = data["history"]
    assert [r["model"] for r in item["runs"]] == [run.RULES, "groq:openai/gpt-oss-20b"]
    detail = admin.get(f"{API}/{item['id']}")
    assert detail.json()["runs"][1]["results"][0]["replies"] and KEYS["groq"] not in detail.text
    admin.get(API)
    with admin.app.state.db_manager.session_factory() as db:  # type: ignore[attr-defined]
        rows = db.query(AIUsageEvent).filter_by(agent=panel.USAGE_AGENT).all()
        assert len(rows) == len(fake.requests) > 0
        assert all(row.conversation_hash is None and row.estimated_cost_brl for row in rows)


def test_stop_and_dead_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run, "forget_real_store", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"keys": {}}'))
    (tmp_path / progress.STOP).touch()
    run.main(["--painel", "--regras", "--saida", str(tmp_path)])
    state = progress.read_state(tmp_path)
    assert state and state["status"] == "stopped" and state["done"] == 0
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait()
    progress.write_state(tmp_path, {**state, "status": "running", "pid": ended.pid})
    dead = progress.read_state(tmp_path)
    assert dead and dead["status"] == "failed"
    progress.write_state(tmp_path, {**state, "status": "running", "pid": os.getpid()})
    alive = progress.read_state(tmp_path)
    assert alive and alive["status"] == "running"


def test_report_id_never_leaves_the_folder(admin: TestClient) -> None:
    for wrong in ("andamento", "..%2F..%2Fetc%2Fpasswd", "20261224-000000"):
        assert admin.get(f"{API}/{wrong}").status_code == 404
