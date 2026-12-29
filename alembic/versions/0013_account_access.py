"""account_access

Telefones cifrados, WhatsApp confirmado da conta e codigos de acesso.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-24 12:00:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa

from app.config import get_settings
from app.database.encrypted_types import ColumnCipher, rewrite_encrypted_columns


# revision identifiers, used by Alembic.
revision: str = "0013"
down_revision: Union[str, Sequence[str], None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (tabela, coluna, tamanho antigo, aceita nulo). O valor cifrado e maior que o telefone
_RESIZED = (
    ("customers", "phone", 32, True),
    ("user_channel_bindings", "external_id_e164", 32, False),
    ("orders", "recipient_phone", 32, True),
    ("reservations", "customer_phone", 32, True),
    ("reservations", "session_id", 128, True),
    ("candidates", "phone", 32, True),
    ("wuzapi_configs", "phone_jid", 120, True),
    ("notification_recipients", "whatsapp_phone", 32, False),
    ("notification_dispatch_logs", "recipient_phone", 160, True),
    ("approval_requests", "approver_phone_e164", 32, True),
    ("conversations", "session_id", 128, False),
)
_USER_COLUMNS = (
    ("phone", sa.String(255)),
    ("phone_verified_at", sa.DateTime(timezone=True)),
    ("access_reset_at", sa.DateTime(timezone=True)),
)


def _resize(*, to_old: bool) -> None:
    # O SQLite ignora o tamanho do VARCHAR, e recriar as tabelas perderia os indices parciais
    if op.get_context().dialect.name == "sqlite":
        return
    for table, column, old, nullable in _RESIZED:
        op.alter_column(
            table,
            column,
            existing_type=sa.String(255 if to_old else old),
            type_=sa.String(old if to_old else 255),
            existing_nullable=nullable,
        )


def _rewrite(*, to_plain: bool) -> None:
    if context.is_offline_mode():
        op.execute(
            "-- Os dados existentes so sao cifrados ao rodar a migration conectada ao banco"
        )
        return
    rewrite_encrypted_columns(op.get_bind(), ColumnCipher(get_settings()), to_plain=to_plain)


def upgrade() -> None:
    op.create_table(
        "account_codes",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("purpose", sa.String(24), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("destination", sa.String(255), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("sends", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('verify_phone', 'forgot_password', 'access_reset')",
            name="ck_account_codes_valid_purpose",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "purpose", name="uq_account_codes_user_purpose"),
    )
    for name, column_type in _USER_COLUMNS:
        op.add_column("users", sa.Column(name, column_type, nullable=True))
    _resize(to_old=False)
    _rewrite(to_plain=False)


def downgrade() -> None:
    op.drop_table("account_codes")
    _rewrite(to_plain=True)
    _resize(to_old=True)
    for name, _type in reversed(_USER_COLUMNS):
        op.drop_column("users", name)
