"""Atualiza um banco SQLite antigo sem perder dados. O PostgreSQL usa o Alembic."""

from __future__ import annotations

import logging

from sqlalchemy import Connection, text

logger = logging.getLogger(__name__)

# Colunas que nasceram depois da primeira versao, por tabela
_NEW_COLUMNS: dict[str, dict[str, str]] = {
    "orders": {
        "idempotency_key": "VARCHAR(128)",
        "recipient_name": "VARCHAR(160)",
        "recipient_phone": "VARCHAR(32)",
        "coupon_code": "VARCHAR(32)",
        "discount_amount": "NUMERIC(10, 2) NOT NULL DEFAULT 0",
        "ready_for_pickup_at": "DATETIME",
        "delivered_at": "DATETIME",
        "payment_reminder_at": "DATETIME",
        "pickup_deadline": "DATE",
        "coupon_phone": "VARCHAR(255)",
        "supplier_arrived_at": "DATETIME",
    },
    "cart_items": {"on_request": "BOOLEAN NOT NULL DEFAULT 0", "request_note": "TEXT"},
    "order_items": {"on_request": "BOOLEAN NOT NULL DEFAULT 0", "request_note": "TEXT", "request_days": "VARCHAR(60)"},
    "carts": {"reminded_at": "DATETIME"},
    "customers": {"marketing_opt_in_at": "DATETIME"},
    "human_handoffs": {
        "summary": "TEXT",
        "recipient_id": "INTEGER REFERENCES notification_recipients(id) ON DELETE SET NULL",
        "seen_at": "DATETIME",
    },
    "coupons": {
        "max_uses_per_customer": "INTEGER DEFAULT 1",
        "campaign_id": "INTEGER REFERENCES campaigns(id) ON DELETE CASCADE",
        "user_id": "INTEGER REFERENCES users(id) ON DELETE CASCADE",
    },
    "users": {
        "permissions_json": "JSON NOT NULL DEFAULT '[]'",
        "totp_secret_enc": "TEXT",
        "totp_verified": "BOOLEAN NOT NULL DEFAULT 0",
        "totp_last_step": "INTEGER",
        "totp_recovery_hashes_json": "JSON NOT NULL DEFAULT '[]'",
        "phone": "VARCHAR(255)",
        "phone_verified_at": "DATETIME",
        "access_reset_at": "DATETIME",
    },
    "deliveries": {
        "supplier_email": "VARCHAR(255)",
        "google_event_id": "VARCHAR(255)",
        "google_event_link": "VARCHAR(500)",
        "google_sync_status": "VARCHAR(32) NOT NULL DEFAULT 'not_connected'",
        "kind": "VARCHAR(16) NOT NULL DEFAULT 'delivery'",
        "idempotency_key": "VARCHAR(128)",
    },
    "categories": {
        "parent_id": "INTEGER",
        "display_order": "INTEGER NOT NULL DEFAULT 0",
        "banner_image_key": "VARCHAR(500)",
    },
    "products": {
        "workflow_status": "VARCHAR(32) NOT NULL DEFAULT 'PUBLISHED'",
        "showcase_position": "INTEGER",
        "has_variants": "BOOLEAN NOT NULL DEFAULT 0",
        "on_request": "BOOLEAN NOT NULL DEFAULT 0",
        "on_request_days": "VARCHAR(60)",
        "active_version_id": "INTEGER",
        "draft_version_id": "INTEGER",
        "embedding_json": "JSON",
    },
    "exchange_requests": {"idempotency_key": "VARCHAR(128)"},
    "store_settings": {"reservation_ttl_minutes": "INTEGER NOT NULL DEFAULT 30"},
    "reservations": {
        "idempotency_key": "VARCHAR(128)",
        "customer_name": "VARCHAR(160)",
        "customer_phone": "VARCHAR(32)",
        "payment_method": "VARCHAR(48)",
        "order_id": "INTEGER",
        "fulfillment": "VARCHAR(16)",
        "unit_price": "NUMERIC(10, 2)",
    },
}

_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_coupons_campaign_user ON coupons (campaign_id, user_id)",
    "CREATE INDEX IF NOT EXISTS ix_deliveries_google_event_id ON deliveries (google_event_id)",
    "CREATE INDEX IF NOT EXISTS ix_orders_cart_id ON orders (cart_id)",
    "CREATE INDEX IF NOT EXISTS ix_orders_idempotency_key ON orders (idempotency_key)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_user_idempotency_key "
    "ON orders (user_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS ix_orders_user_created ON orders (user_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_orders_created_at ON orders (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_product_reviews_order_id ON product_reviews (order_id)",
    "CREATE INDEX IF NOT EXISTS ix_coupons_user_id ON coupons (user_id)",
    "CREATE INDEX IF NOT EXISTS ix_ai_jobs_version_id ON ai_jobs (version_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_tx_provider_payment "
    "ON payment_transactions (provider, provider_payment_id)",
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
    "CREATE INDEX IF NOT EXISTS ix_human_handoffs_recipient_id ON human_handoffs (recipient_id)",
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

_RECIPIENT_FIELDS = "id, event_type, recipient_name, whatsapp_phone, is_active, created_at, updated_at"


def _add_missing_columns(conn: Connection) -> None:
    for table, columns in _NEW_COLUMNS.items():
        existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info('{table}')"))}
        for column, kind in columns.items():
            if existing and column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {kind}"))


def _accept_couriers(conn: Connection) -> None:
    """O SQLite nao altera uma regra CHECK: para aceitar entregador, a tabela e recriada."""
    created = conn.execute(
        text("SELECT sql FROM sqlite_master WHERE type='table' AND name='notification_recipients'")
    ).scalar()
    if not created or "'courier'" in str(created):
        return
    for step in (
        "DROP TABLE IF EXISTS notification_recipients__new",
        "CREATE TABLE notification_recipients__new ("
        "id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, "
        "event_type VARCHAR(48) NOT NULL, "
        "recipient_name VARCHAR(120) NOT NULL, "
        "whatsapp_phone VARCHAR(32) NOT NULL, "
        "is_active BOOLEAN NOT NULL DEFAULT 1, "
        "created_at DATETIME NOT NULL, "
        "updated_at DATETIME NOT NULL, "
        "CONSTRAINT ck_notification_recipients_event_type CHECK (event_type IN "
        "('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff', 'courier')), "
        "CONSTRAINT uq_recipient_event_phone UNIQUE (event_type, whatsapp_phone))",
        f"INSERT INTO notification_recipients__new ({_RECIPIENT_FIELDS}) "
        f"SELECT {_RECIPIENT_FIELDS} FROM notification_recipients",
        "DROP TABLE notification_recipients",
        "ALTER TABLE notification_recipients__new RENAME TO notification_recipients",
        "CREATE INDEX IF NOT EXISTS ix_notification_recipients_event_type "
        "ON notification_recipients (event_type)",
    ):
        conn.execute(text(step))


def upgrade_old_sqlite(conn: Connection) -> None:
    """Colunas, regras e indices que faltam. Rodar de novo nao muda nada."""
    _add_missing_columns(conn)
    _accept_couriers(conn)
    for ddl in _INDEXES:
        try:
            conn.execute(text(ddl))
        except Exception as exc:
            logger.warning("Skipping incremental SQLite index (%s): %s", ddl[:48], exc)
