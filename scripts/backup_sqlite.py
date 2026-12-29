"""Utilitario de backup seguro para SQLite em modo WAL com verificacao de restauracao.

Uso:
    python scripts/backup_sqlite.py --verify-restore
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "alphatrix.db"
DEFAULT_BACKUP_DIR = BASE_DIR / "data" / "backups"


def create_data_files_backup(data_dir: Path, backup_dir: Path, *, stamp: str | None = None) -> Path | None:
    """Compacta diretorios criticos locais (documents, vector_store, objects) com permissao 0o600."""
    target_subdirs = [data_dir / name for name in ("documents", "vector_store", "objects") if (data_dir / name).exists()]
    if not target_subdirs:
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = stamp or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive_path = backup_dir / f"alphatrix_files_{ts}.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tf:
        for sub in target_subdirs:
            tf.add(sub, arcname=sub.name)
    try:
        os.chmod(archive_path, 0o600)
    except OSError:
        pass
    return archive_path


def create_wal_safe_backup(source_db: Path, backup_dir: Path) -> Path:
    """Gera snapshot consistente usando sqlite3.Connection.backup (seguro com WAL ativo)."""
    if not source_db.exists():
        raise FileNotFoundError(f"Banco SQLite nao encontrado em: {source_db}")

    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest_file = backup_dir / f"alphatrix_backup_{stamp}.db"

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
    with tempfile.TemporaryDirectory(prefix="alphatrix_restore_test_") as td:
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


def verify_files_archive(archive_path: Path) -> dict[str, object]:
    """Verifica integridade do arquivo tar.gz de documentos/FAISS/objetos extraindo em pasta temporaria."""
    with tempfile.TemporaryDirectory(prefix="alphatrix_files_restore_") as td:
        with tarfile.open(archive_path, "r:gz") as tf:
            tf.extractall(td, filter="data")
        extracted_root = Path(td)
        members = sum(1 for p in extracted_root.rglob("*") if p.is_file())
        has_faiss_seal = (extracted_root / "vector_store" / "index.integrity.sha256").is_file()
        return {
            "archive_file": str(archive_path),
            "files_count": members,
            "has_faiss_integrity_seal": has_faiss_seal,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description="Backup WAL-safe do SQLite e arquivos ALPHATRIX")
    parser.add_argument("--source", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--include-files", action="store_true", default=True)
    parser.add_argument(
        "--verify-restore",
        action="store_true",
        help="Testa restauracao em pasta temporaria e valida PRAGMA integrity_check",
    )
    args = parser.parse_args()

    backup_file = create_wal_safe_backup(args.source, args.output_dir)
    print(f"Backup WAL-safe criado: {backup_file}")
    files_archive = (
        create_data_files_backup(args.source.parent, args.output_dir)
        if args.include_files
        else None
    )
    if files_archive:
        print(f"Backup de arquivos locais criado: {files_archive}")

    if args.verify_restore:
        report = verify_backup_restore(backup_file)
        if files_archive:
            report["files_verification"] = verify_files_archive(files_archive)
        print(f"Restauracao verificada com sucesso: {report}")


if __name__ == "__main__":
    main()
