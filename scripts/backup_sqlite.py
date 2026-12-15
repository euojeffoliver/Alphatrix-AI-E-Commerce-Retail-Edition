"""Utilitario de backup seguro para SQLite em modo WAL com verificacao de restauracao.

Uso:
    python scripts/backup_sqlite.py --verify-restore
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "akitem.db"
DEFAULT_BACKUP_DIR = BASE_DIR / "data" / "backups"


def create_wal_safe_backup(source_db: Path, backup_dir: Path) -> Path:
    """Gera snapshot consistente usando sqlite3.Connection.backup (seguro com WAL ativo)."""
    if not source_db.exists():
        raise FileNotFoundError(f"Banco SQLite nao encontrado em: {source_db}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_file = backup_dir / f"akitem_backup_{stamp}.db"

    src_conn = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    dst_conn = sqlite3.connect(dest_file)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    try:
        os.chmod(dest_file, 0o600)
    except OSError:
        pass
    return dest_file


def verify_backup_restore(backup_file: Path) -> dict[str, object]:
    """Restaura o backup em diretorio temporario e executa PRAGMA integrity_check + contagem."""
    with tempfile.TemporaryDirectory(prefix="akitem_restore_test_") as td:
        restored = Path(td) / "restored.db"
        shutil.copy2(backup_file, restored)

        conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
        try:
            cur = conn.cursor()
            integrity = cur.execute("PRAGMA integrity_check").fetchone()[0]
            tables = [
                r[0]
                for r in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            products_count = (
                cur.execute("SELECT COUNT(*) FROM products").fetchone()[0]
                if "products" in tables
                else 0
            )
            users_count = (
                cur.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                if "users" in tables
                else 0
            )
        finally:
            conn.close()

    if integrity != "ok":
        raise RuntimeError(f"Falha na verificacao de integridade do backup: {integrity}")

    return {
        "backup_file": str(backup_file),
        "integrity_check": integrity,
        "tables_count": len(tables),
        "users_count": users_count,
        "products_count": products_count,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backup WAL-safe do SQLite AKITEM")
    parser.add_argument("--source", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument(
        "--verify-restore",
        action="store_true",
        help="Testa restauracao em pasta temporaria e valida PRAGMA integrity_check",
    )
    args = parser.parse_args()

    backup_file = create_wal_safe_backup(args.source, args.output_dir)
    print(f"Backup WAL-safe criado: {backup_file}")

    if args.verify_restore:
        report = verify_backup_restore(backup_file)
        print(f"Restauracao verificada com sucesso: {report}")


if __name__ == "__main__":
    main()
