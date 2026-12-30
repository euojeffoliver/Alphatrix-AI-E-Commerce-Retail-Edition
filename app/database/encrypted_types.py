"""Colunas cifradas no banco: telefones e textos onde um telefone pode aparecer.

A cifra (AES-SIV) gera sempre o mesmo resultado para o mesmo valor, entao busca exata, indice e
UNIQUE continuam funcionando. Busca por pedaco (LIKE) nao funciona nessas colunas.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
from typing import Any

import sqlalchemy as sa
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from sqlalchemy import JSON, String, Text
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.types import TypeDecorator

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_PREFIX = "enc1:"
# Cabe o maior valor aceito (160 caracteres) depois de cifrado
ENCRYPTED_STRING_LENGTH = 255


class ColumnCipher:
    """Cifra com a primeira chave e le com qualquer uma das configuradas."""

    def __init__(self, settings: Settings) -> None:
        keys = [*settings.data_encryption_key_list, settings.secret_key.get_secret_value()]
        self._ciphers = [
            AESSIV(hashlib.sha512(b"alphatrix-column-v1:" + key.encode("utf-8")).digest())
            for key in keys
        ]

    def encrypt(self, plain: str) -> str:
        # AES-SIV nao aceita texto vazio, e um campo vazio nao tem o que esconder
        if not plain:
            return plain
        raw = self._ciphers[0].encrypt(plain.encode("utf-8"), None)
        return _PREFIX + base64.urlsafe_b64encode(raw).decode("ascii")

    def decrypt(self, stored: str) -> str | None:
        """Valor sem prefixo e de antes da cifra e volta como esta; None quando nenhuma chave serve."""
        if not stored.startswith(_PREFIX):
            return stored
        try:
            raw = base64.urlsafe_b64decode(stored[len(_PREFIX) :])
        except (binascii.Error, ValueError):
            return None
        for cipher in self._ciphers:
            try:
                return cipher.decrypt(raw, None).decode("utf-8")
            except (InvalidTag, ValueError):
                continue
        return None


def use_column_cipher(dialect: Dialect, settings: Settings) -> None:
    """Prende as chaves a este banco; dois bancos no mesmo processo nao misturam chaves."""
    dialect.alphatrix_column_cipher = ColumnCipher(settings)  # type: ignore[attr-defined]


def _cipher_for(dialect: Dialect) -> ColumnCipher:
    if getattr(dialect, "alphatrix_column_cipher", None) is None:
        use_column_cipher(dialect, get_settings())
    return dialect.alphatrix_column_cipher  # type: ignore[attr-defined]


def _read(stored: str, dialect: Dialect) -> str | None:
    plain = _cipher_for(dialect).decrypt(stored)
    if plain is None:
        logger.error("Valor cifrado ilegivel: confira DATA_ENCRYPTION_KEYS_FILE e SECRET_KEY.")
    return plain


class EncryptedString(TypeDecorator[str]):
    """Texto curto cifrado (telefone, sessao de WhatsApp)."""

    impl = String(ENCRYPTED_STRING_LENGTH)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else _cipher_for(dialect).encrypt(str(value))

    def process_result_value(self, value: Any, dialect: Dialect) -> str | None:
        return None if value is None else _read(value, dialect)


class EncryptedText(EncryptedString):
    """Texto longo cifrado (conversa, observacao, aviso enviado)."""

    impl = Text
    cache_ok = True


class EncryptedJSON(TypeDecorator[Any]):
    """JSON cifrado: a coluna continua JSON e guarda uma unica string."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        return _cipher_for(dialect).encrypt(json.dumps(value, ensure_ascii=False))

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if not isinstance(value, str) or not value.startswith(_PREFIX):
            return value
        plain = _read(value, dialect)
        return {} if plain is None else json.loads(plain)


# Usada tambem pela migration 0013: (tabela, coluna, guarda JSON)
ENCRYPTED_COLUMNS: tuple[tuple[str, str, bool], ...] = (
    ("users", "phone", False),
    ("account_codes", "destination", False),
    ("customers", "phone", False),
    ("user_channel_bindings", "external_id_e164", False),
    ("orders", "recipient_phone", False),
    ("orders", "notes", False),
    ("reservations", "customer_phone", False),
    ("reservations", "session_id", False),
    ("reservations", "notes", False),
    ("deliveries", "notes", False),
    ("exchange_requests", "defect_description", False),
    ("exchange_requests", "notes", False),
    ("candidates", "phone", False),
    ("candidates", "experience_summary", False),
    ("candidates", "interview_answers_json", True),
    ("candidates", "evaluation_summary", False),
    ("wuzapi_configs", "phone_jid", False),
    ("notification_recipients", "whatsapp_phone", False),
    ("notification_dispatch_logs", "recipient_phone", False),
    ("notification_dispatch_logs", "message", False),
    ("notification_dispatch_logs", "error_message", False),
    ("approval_requests", "approver_phone_e164", False),
    ("conversations", "session_id", False),
    ("conversations", "context_json", True),
    ("messages", "content", False),
    ("messages", "metadata_json", True),
    ("human_handoffs", "context_summary", False),
    ("human_handoffs", "summary", False),
    ("human_handoffs", "resolution_notes", False),
    ("pending_inbound_messages", "data_json", True),
    ("pending_inbound_messages", "reply", False),
)


def rewrite_encrypted_columns(
    connection: Connection, cipher: ColumnCipher, *, to_plain: bool = False
) -> dict[str, int]:
    """Cifra o que esta aberto e troca para a primeira chave o que usa chave antiga.

    Roda dentro da transacao de quem chama e para no primeiro valor ilegivel, sem alterar nada.
    `to_plain` desfaz a cifra (downgrade).
    """
    counts: dict[str, int] = {}
    inspector = sa.inspect(connection)
    # Uma migration antiga chama isto antes de as colunas mais novas existirem
    existing = {
        (table, column["name"])
        for table in {name for name, _, _ in ENCRYPTED_COLUMNS} & set(inspector.get_table_names())
        for column in inspector.get_columns(table)
    }
    for table_name, column_name, is_json in ENCRYPTED_COLUMNS:
        if (table_name, column_name) not in existing:
            continue
        table = sa.table(
            table_name, sa.column("id"), sa.column(column_name, JSON() if is_json else Text())
        )
        column = table.c[column_name]
        for row_id, stored in connection.execute(sa.select(table.c.id, column)).all():
            if stored is None:
                continue
            encrypted = isinstance(stored, str) and stored.startswith(_PREFIX)
            if encrypted:
                plain = cipher.decrypt(stored)
                if plain is None:
                    raise RuntimeError(
                        f"Nada foi alterado: nenhuma chave configurada le {table_name}.{column_name}. "
                        "A SECRET_KEY do .env nao e a que criou este banco. Volte o .env anterior ou, "
                        "para comecar do zero, mova o banco para outra pasta."
                    )
            else:
                plain = json.dumps(stored, ensure_ascii=False) if is_json else stored
            if to_plain:
                target: Any = json.loads(plain) if is_json else plain
                changed = encrypted
            else:
                target = cipher.encrypt(plain)
                changed = target != stored
            if changed:
                connection.execute(
                    sa.update(table).where(table.c.id == row_id).values({column_name: target})
                )
                label = f"{table_name}.{column_name}"
                counts[label] = counts.get(label, 0) + 1
    return counts
