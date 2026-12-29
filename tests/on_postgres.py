"""Roda os testes comuns no PostgreSQL, o banco da loja, quando TEST_ALL_ON_POSTGRES=1.

Cada banco SQLite que um teste criaria vira um banco novo e descartavel, copiado de um modelo feito pelas migracoes.
Quem testa o proprio SQLite usa a marca `sqlite_only` e continua nele.
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import secrets

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

import app.database.session as session

ROOT = Path(__file__).resolve().parent.parent
ENABLED = os.environ.get("TEST_ALL_ON_POSTGRES") == "1"
# A loja descartavel da avaliacao e a da conversa de teste sao sempre um arquivo
_ALWAYS_SQLITE = ("alphatrix-evals-", "alphatrix-teste-")


def _address(name: str) -> str:
    return make_url(os.environ["TEST_POSTGRES_URL"]).set(database=name).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def postgres_model() -> Iterator[tuple[Engine, str]]:
    admin = create_engine(os.environ["TEST_POSTGRES_URL"], isolation_level="AUTOCOMMIT")
    name = f"teste_modelo_{secrets.token_hex(4)}"
    with admin.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name}"))
    try:
        config = Config(str(ROOT / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "alembic"))
        config.set_main_option("sqlalchemy.url", _address(name).replace("%", "%%"))
        command.upgrade(config, "head")
        yield admin, name
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
        admin.dispose()


@pytest.fixture(autouse=True)
def _store_on_postgres(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not ENABLED or request.node.get_closest_marker("sqlite_only") or "[sqlite]" in request.node.name:
        yield
        return
    admin, model = request.getfixturevalue("postgres_model")
    original = session.create_db_engine
    names: dict[str, str] = {}
    engines: list[Engine] = []

    def on_postgres(database_url: str, *, echo: bool = False) -> Engine:
        url = make_url(database_url)
        if url.get_backend_name() != "sqlite" or any(name in (url.database or "") for name in _ALWAYS_SQLITE):
            return original(database_url, echo=echo)
        # Banco em memoria e sempre um novo; o mesmo arquivo e sempre o mesmo banco
        key = url.database if url.database not in (None, "", ":memory:") else secrets.token_hex(8)
        if key not in names:
            names[key] = f"teste_{secrets.token_hex(6)}"
            with admin.connect() as connection:
                connection.execute(text(f"CREATE DATABASE {names[key]} TEMPLATE {model}"))
        engines.append(original(_address(names[key]), echo=echo))
        return engines[-1]

    monkeypatch.setattr(session, "create_db_engine", on_postgres)
    yield
    for engine in engines:
        engine.dispose()
    with admin.connect() as connection:
        for name in names.values():
            connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
