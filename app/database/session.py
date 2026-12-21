"""Conexao com o banco operacional (SQLite local, compativel com PostgreSQL)."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import BASE_DIR, Settings, get_settings
from app.database.base import Base

logger = logging.getLogger(__name__)


def _normalize_sqlite_url(database_url: str) -> str:
    """Ensure parent directory exists for relative/absolute file-based SQLite URLs."""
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
    """Create a SQLAlchemy engine configured cleanly for SQLite or PostgreSQL."""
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
        if url.database in (None, "", ":memory:"):
            engine_kwargs["poolclass"] = StaticPool

    engine = create_engine(normalized_url, **engine_kwargs)

    if backend == "sqlite":
        is_memory = url.database in (None, "", ":memory:")

        # SQLite precisa ativar foreign_keys por conexao; WAL evita lock em leituras simultaneas
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    return engine


class DatabaseManager:
    """Encapsulates the SQLAlchemy engine and session factory for an app instance."""

    def __init__(self, database_url: str, *, echo: bool = False) -> None:
        self.database_url = database_url
        self.engine: Engine = create_db_engine(database_url, echo=echo)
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
        """Initialize DB schema in dev/test or verify Alembic-managed DB in production."""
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
            self._ensure_sqlite_incremental_upgrades()
        logger.info(
            "Operational database initialized (dialect=%s, tables=%d)",
            self.dialect,
            len(Base.metadata.tables),
        )

    def _ensure_sqlite_incremental_upgrades(self) -> None:
        """Aplica upgrades idempotentes em bases SQLite ja existentes sem perder dados."""
        with self.engine.begin() as conn:
            order_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('orders')")).fetchall()
            }
            if order_cols and "idempotency_key" not in order_cols:
                conn.execute(text("ALTER TABLE orders ADD COLUMN idempotency_key VARCHAR(128)"))

            user_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('users')")).fetchall()
            }
            if user_cols:
                for col_ddl in (
                    ("permissions_json", "JSON NOT NULL DEFAULT '[]'"),
                    ("totp_secret_enc", "TEXT"),
                    ("totp_verified", "BOOLEAN NOT NULL DEFAULT 0"),
                    ("totp_last_step", "INTEGER"),
                    ("totp_recovery_hashes_json", "JSON NOT NULL DEFAULT '[]'"),
                ):
                    if col_ddl[0] not in user_cols:
                        conn.execute(text(f"ALTER TABLE users ADD COLUMN {col_ddl[0]} {col_ddl[1]}"))

            delivery_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('deliveries')")).fetchall()
            }
            if delivery_cols:
                for col_ddl in (
                    ("supplier_email", "VARCHAR(255)"),
                    ("google_event_id", "VARCHAR(255)"),
                    ("google_event_link", "VARCHAR(500)"),
                    ("google_sync_status", "VARCHAR(32) NOT NULL DEFAULT 'not_connected'"),
                ):
                    if col_ddl[0] not in delivery_cols:
                        conn.execute(text(f"ALTER TABLE deliveries ADD COLUMN {col_ddl[0]} {col_ddl[1]}"))

            cat_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('categories')")).fetchall()
            }
            if cat_cols:
                for col_ddl in (
                    ("parent_id", "INTEGER"),
                    ("display_order", "INTEGER NOT NULL DEFAULT 0"),
                    ("banner_image_key", "VARCHAR(500)"),
                ):
                    if col_ddl[0] not in cat_cols:
                        conn.execute(text(f"ALTER TABLE categories ADD COLUMN {col_ddl[0]} {col_ddl[1]}"))

            prod_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('products')")).fetchall()
            }
            if prod_cols:
                for col_ddl in (
                    ("workflow_status", "VARCHAR(32) NOT NULL DEFAULT 'PUBLISHED'"),
                    ("showcase_position", "INTEGER"),
                    ("has_variants", "BOOLEAN NOT NULL DEFAULT 0"),
                    ("active_version_id", "INTEGER"),
                    ("draft_version_id", "INTEGER"),
                    ("embedding_json", "JSON"),
                ):
                    if col_ddl[0] not in prod_cols:
                        conn.execute(text(f"ALTER TABLE products ADD COLUMN {col_ddl[0]} {col_ddl[1]}"))

            for table_name in ("reservations", "deliveries", "exchange_requests"):
                t_cols = {
                    row[1] for row in conn.execute(text(f"PRAGMA table_info('{table_name}')")).fetchall()
                }
                if t_cols and "idempotency_key" not in t_cols:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN idempotency_key VARCHAR(128)"))

            store_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('store_settings')")).fetchall()
            }
            if store_cols and "reservation_ttl_minutes" not in store_cols:
                conn.execute(
                    text("ALTER TABLE store_settings ADD COLUMN reservation_ttl_minutes INTEGER NOT NULL DEFAULT 5")
                )

            resv_cols = {
                row[1] for row in conn.execute(text("PRAGMA table_info('reservations')")).fetchall()
            }
            if resv_cols:
                for col_ddl in (
                    ("customer_name", "VARCHAR(160)"),
                    ("customer_phone", "VARCHAR(32)"),
                    ("payment_method", "VARCHAR(48)"),
                    ("order_id", "INTEGER"),
                ):
                    if col_ddl[0] not in resv_cols:
                        conn.execute(text(f"ALTER TABLE reservations ADD COLUMN {col_ddl[0]} {col_ddl[1]}"))

            # Atualiza CHECK constraint de notification_recipients em SQLite legado para aceitar 'courier'
            nr_sql_row = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name='notification_recipients'")
            ).fetchone()
            if nr_sql_row and nr_sql_row[0] and "'courier'" not in str(nr_sql_row[0]):
                conn.execute(text("DROP TABLE IF EXISTS notification_recipients__new"))
                conn.execute(
                    text(
                        "CREATE TABLE notification_recipients__new ("
                        "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
                        "event_type VARCHAR(48) NOT NULL, "
                        "recipient_name VARCHAR(120) NOT NULL, "
                        "whatsapp_phone VARCHAR(32) NOT NULL, "
                        "is_active BOOLEAN NOT NULL DEFAULT 1, "
                        "created_at DATETIME NOT NULL, "
                        "updated_at DATETIME NOT NULL, "
                        "CONSTRAINT ck_notification_recipients_event_type "
                        "CHECK (event_type IN ('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff', 'courier')), "
                        "CONSTRAINT uq_recipient_event_phone UNIQUE (event_type, whatsapp_phone)"
                        ")"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO notification_recipients__new "
                        "(id, event_type, recipient_name, whatsapp_phone, is_active, created_at, updated_at) "
                        "SELECT id, event_type, recipient_name, whatsapp_phone, is_active, created_at, updated_at "
                        "FROM notification_recipients"
                    )
                )
                conn.execute(text("DROP TABLE notification_recipients"))
                conn.execute(text("ALTER TABLE notification_recipients__new RENAME TO notification_recipients"))
                conn.execute(
                    text(
                        "CREATE INDEX IF NOT EXISTS ix_notification_recipients_event_type "
                        "ON notification_recipients (event_type)"
                    )
                )

            index_ddls = (
                "CREATE INDEX IF NOT EXISTS ix_deliveries_google_event_id ON deliveries (google_event_id)",
                "CREATE INDEX IF NOT EXISTS ix_orders_cart_id ON orders (cart_id)",
                "CREATE INDEX IF NOT EXISTS ix_orders_idempotency_key ON orders (idempotency_key)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_user_idempotency_key "
                "ON orders (user_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
                "CREATE INDEX IF NOT EXISTS ix_orders_user_created ON orders (user_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_carts_user_status ON carts (user_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_documents_uploaded_by_user_id ON documents (uploaded_by_user_id)",
                "CREATE INDEX IF NOT EXISTS ix_messages_conv_created ON messages (conversation_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_deliveries_status_window "
                "ON deliveries (status, scheduled_start, scheduled_end)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_deliveries_active_slot_start "
                "ON deliveries (scheduled_start) WHERE status IN ('scheduled', 'rescheduled', 'in_transit')",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_carts_user_active "
                "ON carts (user_id) WHERE user_id IS NOT NULL AND status = 'active'",
                "CREATE INDEX IF NOT EXISTS ix_reservations_status_expires "
                "ON reservations (status, expires_at)",
                "CREATE INDEX IF NOT EXISTS ix_reservations_product_status "
                "ON reservations (product_id, status)",
                "CREATE INDEX IF NOT EXISTS ix_reservations_customer_phone "
                "ON reservations (customer_phone)",
                "CREATE INDEX IF NOT EXISTS ix_reservations_order_id "
                "ON reservations (order_id)",
                "CREATE INDEX IF NOT EXISTS ix_human_handoffs_status_priority_created "
                "ON human_handoffs (status, priority, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_dispatch_logs_event_created "
                "ON notification_dispatch_logs (event_type, created_at)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_reservations_idempotency_key "
                "ON reservations (idempotency_key)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_deliveries_idempotency_key "
                "ON deliveries (idempotency_key)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_exchange_requests_idempotency_key "
                "ON exchange_requests (idempotency_key)",
            )
            for ddl in index_ddls:
                try:
                    conn.execute(text(ddl))
                except Exception as exc:
                    logger.warning("Skipping incremental SQLite index (%s): %s", ddl[:48], exc)

        # Restringe permissao do arquivo SQLite local ao proprietario (0o600)
        url = make_url(_normalize_sqlite_url(self.database_url))
        if url.database and url.database != ":memory:":
            db_file = Path(url.database)
            if db_file.exists():
                try:
                    os.chmod(db_file, 0o600)
                except OSError:
                    pass

    def get_session(self) -> Generator[Session, None, None]:
        """Yield a managed SQLAlchemy Session and ensure closure."""
        session = self.session_factory()
        try:
            yield session
        finally:
            session.close()

    def check_health(self) -> dict[str, Any]:
        """Execute a lightweight connectivity check (`SELECT 1`) and measure latency."""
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
        """Dispose connection pool resources cleanly on shutdown."""
        self.engine.dispose()


def create_database_manager(settings: Settings | None = None) -> DatabaseManager:
    """Factory creating a DatabaseManager from application settings."""
    resolved_settings = settings or get_settings()
    return DatabaseManager(
        database_url=resolved_settings.database_url,
        echo=False,
    )


def get_db(request: Request) -> Generator[Session, None, None]:
    """FastAPI dependency yielding a database session from the active app state."""
    db_manager: DatabaseManager = request.app.state.db_manager
    yield from db_manager.get_session()
