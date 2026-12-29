"""PostgreSQL da loja no Mac, com os programas do Postgres.app (https://postgresapp.com, versao 16).

    .venv/bin/python scripts/local_postgres.py setup    cria o banco, o usuario da loja e as tabelas
    .venv/bin/python scripts/local_postgres.py use      faz backup, passa os dados do SQLite e troca o .env
    .venv/bin/python scripts/local_postgres.py start    liga (o start_server.py ja faz isso)
    .venv/bin/python scripts/local_postgres.py stop     desliga

Em servidor, quem cuida do banco e o deploy/docker-compose.prod.yml. Aqui o banco so aceita conexao deste computador
e pede senha. Os dados ficam fora de Documentos, porque uma pasta sincronizada com a nuvem estraga o banco.
"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import sqlalchemy as sa  # noqa: E402

BIN = Path("/Applications/Postgres.app/Contents/Versions/16/bin")
HOME = Path.home() / "Library" / "Application Support" / "ALPHATRIX" / "postgres"
CLUSTER, LOG, ADMIN_PASSWORD, STORE_PASSWORD = HOME / "dados", HOME / "postgres.log", HOME / "senha-admin", HOME / "senha-loja"
PORT, ADMIN, STORE, DATABASE = 5434, "alphatrix_admin", "alphatrix_app", "alphatrix"


def _address(user: str, password_file: Path, database: str) -> str:
    password = password_file.read_text(encoding="ascii").strip()
    return f"postgresql+psycopg://{user}:{password}@127.0.0.1:{PORT}/{database}"


def _run(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([str(BIN / name), *args], text=True, capture_output=True, check=False)


def is_running() -> bool:
    return _run("pg_ctl", "-D", str(CLUSTER), "status").returncode == 0


def start() -> None:
    if is_running():
        return
    started = _run("pg_ctl", "-D", str(CLUSTER), "-l", str(LOG), "-w", "start")
    if started.returncode:
        raise SystemExit(f"O PostgreSQL não ligou. O motivo está em {LOG}")


def stop() -> None:
    if CLUSTER.exists() and is_running():
        _run("pg_ctl", "-D", str(CLUSTER), "-m", "fast", "-w", "stop")


def start_for(database_url: str) -> bool:
    """Liga e atualiza as tabelas quando a loja usa este banco. Devolve se era o caso."""
    if not CLUSTER.exists() or f"@127.0.0.1:{PORT}/" not in database_url:
        return False
    start()
    _migrate(database_url)
    return True


def _migrate(url: str) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BASE_DIR, env={**os.environ, "DATABASE_URL": url}, text=True, capture_output=True, check=False,
    )
    if done.returncode:
        raise SystemExit(f"As tabelas não foram atualizadas:\n{done.stderr[-1500:]}")


def _new_password(path: Path) -> None:
    if not path.exists():
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as file:
            file.write(secrets.token_hex(24))


def setup() -> None:
    if not (BIN / "initdb").exists():
        raise SystemExit("Coloque o Postgres.app com a versão 16 na pasta Aplicativos.")
    HOME.mkdir(parents=True, exist_ok=True)
    HOME.chmod(0o700)
    _new_password(ADMIN_PASSWORD)
    _new_password(STORE_PASSWORD)
    if not CLUSTER.exists():
        made = _run(
            "initdb", "-D", str(CLUSTER), "-U", ADMIN, f"--pwfile={ADMIN_PASSWORD}", "--auth=scram-sha-256",
            "-E", "UTF8", "--locale=en_US.UTF-8", "--data-checksums",
        )
        if made.returncode:
            raise SystemExit(made.stderr)
        with (CLUSTER / "postgresql.conf").open("a", encoding="utf-8") as config:
            config.write(f"\nlisten_addresses = '127.0.0.1'\nport = {PORT}\nunix_socket_directories = ''\n")
    start()
    engine = sa.create_engine(_address(ADMIN, ADMIN_PASSWORD, "postgres"), isolation_level="AUTOCOMMIT")
    password = STORE_PASSWORD.read_text(encoding="ascii").strip()
    with engine.connect() as connection:
        if not connection.scalar(sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"), {"name": STORE}):
            connection.exec_driver_sql(
                f"CREATE ROLE {STORE} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD '{password}'"
            )
        if not connection.scalar(sa.text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": DATABASE}):
            connection.exec_driver_sql(f"CREATE DATABASE {DATABASE} OWNER {STORE}")
            connection.exec_driver_sql(f"REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC")
    engine.dispose()
    # So o administrador instala extensoes
    engine = sa.create_engine(_address(ADMIN, ADMIN_PASSWORD, DATABASE), isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        for name in ("btree_gist", "vector"):
            connection.exec_driver_sql(f"CREATE EXTENSION IF NOT EXISTS {name}")
    engine.dispose()
    _migrate(_address(STORE, STORE_PASSWORD, DATABASE))
    print(f"PostgreSQL pronto em 127.0.0.1:{PORT}. As senhas estão em {HOME}")


def use() -> None:
    from app.config import get_settings
    from app.database.session import _normalize_sqlite_url
    from scripts.move_to_postgres import MoveError, move
    from scripts.run_wuzapi import is_port_open

    if is_port_open("127.0.0.1", 8000):
        raise SystemExit("Desligue a loja antes: o que entrasse agora ficaria para trás.")
    settings = get_settings()
    url = sa.make_url(_normalize_sqlite_url(settings.database_url))
    if url.get_backend_name() != "sqlite":
        raise SystemExit("A loja já usa PostgreSQL.")
    start()
    source, new_url = Path(str(url.database)), _address(STORE, STORE_PASSWORD, DATABASE)
    kept = settings.resolved_data_dir / "backups" / f"antes-do-postgres-{datetime.now():%Y%m%d-%H%M%S}"
    kept.mkdir(parents=True)
    kept.chmod(0o700)
    for file in (source, Path(f"{source}-wal"), BASE_DIR / ".env"):
        if file.exists():
            shutil.copy2(file, kept / file.name)
    try:
        moved = move(source, new_url, settings)
    except MoveError as exc:
        raise SystemExit(f"A loja continua no SQLite. {exc}") from exc
    _point_env_to(BASE_DIR / ".env", new_url)
    print(f"Pronto: {sum(moved.values())} registros conferidos, e a loja usa o PostgreSQL. O banco antigo e o .env estão em {kept}")


def _point_env_to(path: Path, url: str) -> None:
    text = path.read_text(encoding="utf-8")
    for name, value in (("DATABASE_URL", url), ("AUTO_CREATE_SCHEMA", "false")):
        text, found = re.subn(rf"(?m)^{name}=.*$", lambda _m, n=name, v=value: f'{n}="{v}"', text)
        if not found:
            text = f'{text.rstrip()}\n{name}="{value}"\n'
    # Troca de uma vez: se cair no meio, o .env antigo continua inteiro
    new = path.with_name(".env.novo")
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        file.write(text)
    new.replace(path)


if __name__ == "__main__":
    actions = {"setup": setup, "use": use, "start": start, "stop": stop}
    if len(sys.argv) != 2 or sys.argv[1] not in actions:
        raise SystemExit(__doc__)
    actions[sys.argv[1]]()
