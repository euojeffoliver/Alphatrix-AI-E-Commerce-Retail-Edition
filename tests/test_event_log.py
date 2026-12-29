"""Log original selado e a explicacao por regra, conferida contra ele."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from datetime import timedelta
import logging
from pathlib import Path
import re

from pydantic import SecretStr
import pytest

from app.config import Settings
from app.core import event_log
from app.services import log_explainer as logs
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_admin_store import unlock_security

URL = "/api/v1/admin/store/logs"
TODAY = [now_brasilia().date()]


@pytest.fixture
def writer(test_settings: Settings) -> Iterator[event_log.EventLogHandler]:
    handler = event_log.EventLogHandler(test_settings)
    yield handler
    handler.close()


def write(handler: logging.Handler, message: str, level: int = logging.WARNING, *, minutes: float = 0) -> None:
    record = logging.LogRecord("app.teste", level, "x.py", 7, message, None, None)
    # Meio-dia de hoje: o teste nao depende da hora em que roda
    noon = now_brasilia().replace(hour=12, minute=0, second=0, microsecond=0)
    record.created = (noon + timedelta(minutes=minutes)).timestamp()
    handler.handle(record)


def the_file(settings: Settings) -> Path:
    (path,) = event_log.folder_of(settings).glob("*.log")
    return path


def test_line_is_written_at_once_without_personal_data(writer, test_settings: Settings) -> None:
    write(writer, "Cliente ana@loja.com ligou de (11) 98888-7777, token=abc123", logging.INFO)
    try:
        raise ValueError("CPF 123.456.789-00")
    except ValueError:
        import sys

        writer.handle(logging.LogRecord("app.x", logging.ERROR, "x.py", 9, "Falhou", None, sys.exc_info()))
    text = the_file(test_settings).read_text(encoding="utf-8")
    assert not any(secret in text for secret in ("ana@", "98888", "abc123", "123.456"))
    first, second = event_log.read_days(test_settings, TODAY)
    broken = first if first.error else second
    assert broken.error == "ValueError" and "test_event_log.py" in broken.path[0]
    assert {first.seal, second.seal} == {"ok"}
    assert the_file(test_settings).stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "tamper",
    [
        lambda lines: [lines[0], lines[1].replace("dois", "nove"), *lines[2:]],
        lambda lines: [lines[0], *lines[2:]],
        lambda lines: [lines[0], lines[2], lines[1], *lines[3:]],
        lambda lines: [lines[0], "texto solto", *lines[1:]],
    ],
    ids=["mudou", "tirou", "trocou a ordem", "colocou"],
)
def test_changed_file_is_noticed(writer, test_settings: Settings, tamper) -> None:
    for minute, word in enumerate(("um", "dois", "tres", "quatro")):
        write(writer, word, minutes=minute)
    path = the_file(test_settings)
    path.write_text("\n".join([*tamper(path.read_text().splitlines()), ""]))
    seals = [line.seal for line in event_log.read_days(test_settings, TODAY)]
    assert "changed" in seals and seals[0] == "ok"
    assert logs.overview(test_settings, "today")["changed"] >= 1


def test_new_secret_key_is_not_an_accusation(writer, test_settings: Settings) -> None:
    write(writer, "um")
    write(writer, "dois")
    other = test_settings.model_copy(update={"secret_key": SecretStr("z" * 40)})
    assert [line.seal for line in event_log.read_days(other, TODAY)] == ["unknown", "unknown"]


def test_half_written_line_waits(writer, test_settings: Settings) -> None:
    write(writer, "um")
    with the_file(test_settings).open("a") as file:
        file.write("abc {\"time\"")
    assert len(event_log.read_days(test_settings, TODAY)) == 1


def test_explanation_joins_what_is_close_and_keeps_every_line(writer, test_settings: Settings) -> None:
    down = "IA indisponivel, conversa enviada para a equipe: ExternalServiceError"
    for minute in (0, 4, 10, 90):
        write(writer, down, logging.ERROR, minutes=minute)
    write(writer, "Domain error [VALIDATION_ERROR] on POST /x: O CEP tem 8 números.", minutes=1)
    write(writer, "algo que ninguem previu", minutes=2)
    write(writer, "GET / -> 200", logging.INFO, minutes=3)
    data = logs.overview(test_settings, "today")
    assert data["complete"] and data["records"] == 7 and data["routine"] == 1 and data["changed"] == 0
    assert data["weights"] == {"urgent": 2, "watch": 1, "handled": 1}
    late, early, unknown, refused = data["events"]
    day = f"{now_brasilia():%d/%m}"
    assert (early["count"], early["when"]) == (3, f"{day}, entre 12:00 e 12:10")
    assert (late["count"], late["when"]) == (1, f"{day} às 13:30")
    assert refused["quote"] == "O CEP tem 8 números."
    assert unknown["title"] == "Registro técnico sem explicação pronta" and unknown["where"] == "app.teste:7"
    lines = logs.records(test_settings, period="today", event=early["id"])
    assert lines["total"] == 3 and {line["message"] for line in lines["records"]} == {down}


def test_client_without_an_answer_needs_the_manager(writer, test_settings: Settings) -> None:
    write(writer, "Domain error [CONFIGURATION_ERROR] on POST /api/v1/chat/message: Falta a chave do Google.")
    write(writer, "Domain error [CONFIGURATION_ERROR] on PUT /api/v1/admin/x: Falta a chave do Google.")
    weights = {event["title"]: event["weight"] for event in logs.overview(test_settings, "today")["events"]}
    assert weights == {
        "A IA não respondeu a um cliente no site, por este motivo": "urgent",
        "Uma ação não terminou, e a pessoa viu este aviso": "watch",
    }


@pytest.mark.parametrize("field, wrong", [("count", 9), ("when", "ontem"), ("title", "Tudo certo"), ("quote", "outro aviso")])
def test_wrong_explanation_is_caught(writer, test_settings: Settings, field: str, wrong: object) -> None:
    write(writer, "Domain error [VALIDATION_ERROR] on POST /x: Falta o nome.")
    lines = event_log.read_days(test_settings, TODAY)
    events = logs.explain(lines)
    assert logs.verify(events, lines) and events[0]["verified"]
    events[0][field] = wrong
    logs.verify(events, lines)
    assert events[0]["verified"] is False
    assert logs.verify([], lines) is False


def test_old_files_leave_whole(test_settings: Settings) -> None:
    folder = event_log.folder_of(test_settings)
    folder.mkdir(parents=True)
    today = now_brasilia().date()
    for back in (40, 31, 29, 3, 2, 1, 0):
        (folder / f"{(today - timedelta(days=back)).isoformat()}_000000-aa.log").write_text("x\n")
    assert event_log.prune_event_log(test_settings) == 2
    assert len(list(folder.glob("*.log"))) == 5


def test_every_warning_in_the_code_has_an_explanation() -> None:
    """Aviso novo no codigo sem regra aqui: o gestor veria so um texto tecnico."""
    missing = []
    for path in Path("app").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"warning", "error", "exception", "critical"}
                and getattr(node.func.value, "id", "") == "logger"
            ):
                text = re.sub(r"%[\d.]*[sdf]", "X", ast.literal_eval(node.args[0]))
                if logs._rule_of(text) is None:
                    missing.append(f"{path}:{node.lineno} {text}")
    assert missing == []


def test_panel_needs_the_2fa_and_shows_the_real_log(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    for path in (URL, f"{URL}/records"):
        assert store.client.get(path).status_code == 403
    unlock_security(store.client)
    data = store.client.get(URL).json()
    # As duas recusas acima ja estao no log e na explicacao
    refused = next(event for event in data["events"] if "Segurança e sistema" in (event["quote"] or ""))
    assert refused["count"] == 2 and data["complete"]
    lines = store.client.get(f"{URL}/records", params={"event": refused["id"], "level": "problems"}).json()
    assert lines["total"] == 2 and all(line["seal"] == "ok" for line in lines["records"])
    assert store.client.get(f"{URL}/records", params={"search": "nada-disso-existe"}).json()["total"] <= 2
    assert store.client.get(URL, params={"period": "ano"}).status_code == 422
