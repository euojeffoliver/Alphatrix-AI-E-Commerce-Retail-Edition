"""Configuração do ambiente Alembic compartilhando Base.metadata do ALPHATRIX (SQLite e PostgreSQL)."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

import app.database.models  # noqa: F401 — registra todos os modelos ORM no metadata
from app.config import get_settings
from app.database.base import Base
from app.database.session import _normalize_sqlite_url

config = context.config

if config.config_file_name is not None:
    # Migrations tambem rodam dentro do processo da app: nao silencia os loggers ja criados
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    """Resolve URL priorizando override explícito do Config/CLI ou Settings."""
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured and configured != "driver://user:pass@localhost/dbname":
        return _normalize_sqlite_url(configured)

    env_override = (os.environ.get("DATABASE_URL") or "").strip()
    if env_override:
        return _normalize_sqlite_url(env_override)

    return _normalize_sqlite_url(get_settings().database_url)


def run_migrations_offline() -> None:
    """Executa migrations em modo offline gerando DDL SQL puro."""
    url = _resolve_database_url()
    is_sqlite = url.startswith("sqlite")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        render_as_batch=is_sqlite,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Executa migrations conectadas a um Engine SQLAlchemy."""
    url = _resolve_database_url()
    is_sqlite = url.startswith("sqlite")
    section = dict(config.get_section(config.config_ini_section, {}))
    section["sqlalchemy.url"] = url

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=is_sqlite,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
