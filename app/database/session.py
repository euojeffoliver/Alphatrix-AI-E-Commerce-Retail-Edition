"""Conexao com o banco: PostgreSQL ou SQLite."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import Connection, Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import BASE_DIR, Settings, get_settings
from app.database.agent_names import rename_agents
from app.database.base import Base
from app.database.encrypted_types import (
    ColumnCipher,
    rewrite_encrypted_columns,
    use_column_cipher,
)
from app.database.request_slots import POOL_KEPT, POOL_LIMIT, RequestSlots
from app.database.sqlite_upgrades import upgrade_old_sqlite

logger = logging.getLogger(__name__)

# Em `Session.info`: devolve a vaga antes do fim, para quem vai esperar sem usar o banco
LEAVE_SLOT = "leave_slot"


def _normalize_sqlite_url(database_url: str) -> str:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite":
        return database_url

    db_path = url.database
    if not db_path or db_path == ":memory:":
        return database_url

    resolved = Path(db_path)
    if not resolved.is_absolute():
        resolved = (BASE_DIR / resolved).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{resolved}"


def create_db_engine(database_url: str, *, echo: bool = False) -> Engine:
    normalized_url = _normalize_sqlite_url(database_url)
    url = make_url(normalized_url)
    backend = url.get_backend_name()

    engine_kwargs: dict[str, Any] = {
        "echo": echo,
        "future": True,
        "pool_pre_ping": True,
    }

    if backend == "sqlite":
        engine_kwargs["connect_args"] = {"check_same_thread": False}
    elif backend == "postgresql":
        # Sem isto, a data volta no fuso do servidor, e a agenda mostraria outra hora
        engine_kwargs["connect_args"] = {"options": "-c timezone=UTC"}
    if backend == "sqlite" and url.database in (None, "", ":memory:"):
        engine_kwargs["poolclass"] = StaticPool
    else:
        engine_kwargs |= {"pool_size": POOL_KEPT, "max_overflow": POOL_LIMIT - POOL_KEPT}

    engine = create_engine(normalized_url, **engine_kwargs)

    if backend == "sqlite":
        is_memory = url.database in (None, "", ":memory:")

        # SQLite precisa ativar foreign_keys por conexao; WAL evita lock em leituras simultaneas
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=15000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        # O SQLite ignora FOR UPDATE: sem isto, dois toques em "pagar" leem o pedido ainda pendente
        # e os dois confirmam. Reservar a gravacao antes de ler faz o segundo esperar o primeiro
        @event.listens_for(engine, "before_execute")
        def _lock_before_reading(
            conn: Connection, statement: Any, _multi: Any, _params: Any, _options: Any
        ) -> None:
            if getattr(statement, "_for_update_arg", None) is None:
                return
            if not conn.connection.dbapi_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


class DatabaseManager:
    def __init__(
        self, database_url: str, *, echo: bool = False, settings: Settings | None = None
    ) -> None:
        self.database_url = database_url
        self.settings = settings or get_settings()
        self.engine: Engine = create_db_engine(database_url, echo=echo)
        self.slots = RequestSlots()
        use_column_cipher(self.engine.dialect, self.settings)
        self.session_factory: sessionmaker[Session] = sessionmaker(
            bind=self.engine,
            autocommit=False,
            autoflush=False,
            expire_on_commit=False,
        )

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    def init_db(self, *, auto_create: bool = True) -> None:
        """Cria as tabelas no desenvolvimento. Em producao so confere: quem mexe la e o Alembic."""
        import app.database.models  # noqa: F401 — registra todos os modelos no metadata

        if not auto_create:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info(
                "Operational database schema managed via Alembic (dialect=%s, skip_create_all=True)",
                self.dialect,
            )
            return

        Base.metadata.create_all(bind=self.engine)
        if self.dialect == "sqlite":
            self._update_sqlite_file()
        logger.info(
            "Operational database initialized (dialect=%s, tables=%d)",
            self.dialect,
            len(Base.metadata.tables),
        )

    def _update_sqlite_file(self) -> None:
        """Traz um arquivo SQLite antigo para o formato atual, cifra os telefones e fecha a permissao dele."""
        with self.engine.begin() as conn:
            upgrade_old_sqlite(conn)
            rename_agents(conn)

            # Telefones gravados antes da cifra. Depois da primeira vez, nada muda
            changed = rewrite_encrypted_columns(conn, ColumnCipher(self.settings))

        if changed:
            # Sem o VACUUM, o texto aberto antigo continuaria legivel dentro do arquivo
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text("VACUUM"))
                conn.execute(text("PRAGMA wal_checkpoint(TRUNCATE)"))
            logger.info("Dados pessoais cifrados no banco: %d valores", sum(changed.values()))

        # So o dono do computador le o arquivo
        url = make_url(_normalize_sqlite_url(self.database_url))
        if url.database and url.database != ":memory:":
            db_file = Path(url.database)
            if db_file.exists():
                try:
                    os.chmod(db_file, 0o600)
                except OSError:
                    pass

    def check_health(self) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            with self.engine.connect() as connection:
                result = connection.execute(text("SELECT 1")).scalar_one()
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            healthy = result == 1
            return {
                "healthy": healthy,
                "dialect": self.dialect,
                "latency_ms": latency_ms,
            }
        except Exception as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.error("Database health check failed: %s", exc)
            return {
                "healthy": False,
                "dialect": self.dialect,
                "latency_ms": latency_ms,
                "error": str(exc),
            }

    def dispose(self) -> None:
        self.engine.dispose()


def create_database_manager(settings: Settings | None = None) -> DatabaseManager:
    resolved_settings = settings or get_settings()
    return DatabaseManager(
        database_url=resolved_settings.database_url,
        echo=False,
        settings=resolved_settings,
    )


async def get_db(request: Request) -> AsyncGenerator[Session, None]:
    """Sessao do banco para uma requisicao, depois de esperar a vez."""
    db_manager: DatabaseManager = request.app.state.db_manager
    leave = await db_manager.slots.take(request.url.path)
    session = db_manager.session_factory()
    session.info[LEAVE_SLOT] = leave
    try:
        yield session
    finally:
        try:
            # Em thread: desfazer uma transacao fala com o banco
            await run_in_threadpool(session.close)
        finally:
            leave()
