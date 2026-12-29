"""Gera e troca a chave que cifra os segredos do banco.

Uso:
    python -m app.core.encryption_keys generate   # imprime uma chave nova
    python -m app.core.encryption_keys reencrypt  # regrava tudo com a primeira chave configurada
"""

from __future__ import annotations

import argparse
import sys

from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.base import Base
from app.database.encrypted_types import ColumnCipher, rewrite_encrypted_columns
from app.services.security import decrypt_secret, encrypt_secret


def reencrypt_all_secrets(db: Session, settings: Settings) -> dict[str, int]:
    """Regrava toda coluna `*_enc` e os dados pessoais cifrados; se algum valor nao puder ser lido, nada e alterado."""
    counts: dict[str, int] = {}
    unreadable: list[str] = []
    for mapper in Base.registry.mappers:
        columns = [attr.key for attr in mapper.column_attrs if attr.key.endswith("_enc")]
        if not columns:
            continue
        for row in db.scalars(select(mapper.class_).with_for_update()):
            for column in columns:
                stored = getattr(row, column)
                if not stored:
                    continue
                plain = decrypt_secret(stored, settings)
                label = f"{mapper.local_table.name}.{column}"
                if not plain:
                    unreadable.append(label)
                    continue
                setattr(row, column, encrypt_secret(plain, settings))
                counts[label] = counts.get(label, 0) + 1
    if unreadable:
        db.rollback()
        raise RuntimeError(
            "Nada foi alterado: ha segredos que nenhuma chave configurada consegue ler em "
            + ", ".join(sorted(set(unreadable)))
        )
    # Telefones e conversas usam outra cifra, que permite busca exata
    try:
        counts.update(rewrite_encrypted_columns(db.connection(), ColumnCipher(settings)))
    except RuntimeError:
        db.rollback()
        raise
    record_audit_log(
        db,
        action="security.secrets_reencrypted",
        entity_type="installation",
        actor_channel="cli",
        after_data={"rows": sum(counts.values())},
    )
    db.commit()
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("generate", "reencrypt"))
    command = parser.parse_args(argv).command
    if command == "generate":
        print(Fernet.generate_key().decode("ascii"))
        return 0

    from app.database.session import create_database_manager

    settings = get_settings()
    if not settings.data_encryption_key_list:
        print("Configure DATA_ENCRYPTION_KEYS_FILE antes de regravar os segredos.", file=sys.stderr)
        return 1
    manager = create_database_manager(settings)
    try:
        with manager.session_factory() as db:
            counts = reencrypt_all_secrets(db, settings)
    except RuntimeError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        manager.dispose()
    for label, total in sorted(counts.items()):
        print(f"{label}: {total}")
    print("Concluido. As sessoes abertas foram encerradas e todos precisam entrar de novo.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
