"""Limpa dados locais (SQLite, Wuzapi dbdata, PDFs, vetores FAISS e uploads) para iniciar zerado."""

from __future__ import annotations

from pathlib import Path
import sys

from sqlalchemy import inspect, text

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.config import get_settings
from app.database.session import create_database_manager


def _wipe_dir_contents(directory: Path) -> int:
    removed = 0
    if not directory.exists():
        return 0
    for item in directory.iterdir():
        if item.name == ".gitkeep":
            continue
        if item.is_dir():
            for child in item.rglob("*"):
                if child.is_file():
                    child.unlink()
                    removed += 1
            for child in sorted(item.rglob("*"), reverse=True):
                if child.is_dir():
                    child.rmdir()
            item.rmdir()
        else:
            item.unlink()
            removed += 1
    return removed


def reset_workspace_data() -> dict[str, int]:
    """Remove banco operacional e arquivos gerados, recriando schema vazio."""
    settings = get_settings()
    settings.ensure_directories()

    removed_files = 0
    for directory in (
        settings.resolved_documents_dir,
        settings.resolved_vector_store_dir,
        settings.resolved_uploads_dir,
        settings.resolved_data_dir / "backups",
        settings.resolved_data_dir / "wuzapi" / "dbdata",
    ):
        removed_files += _wipe_dir_contents(directory)

    for db_file in settings.resolved_data_dir.glob("akitem.db*"):
        if db_file.is_file():
            db_file.unlink()
            removed_files += 1

    db_manager = create_database_manager(settings)
    db_manager.init_db()
    counts: dict[str, int] = {}
    with db_manager.engine.connect() as conn:
        for table in sorted(inspect(db_manager.engine).get_table_names()):
            counts[table] = int(conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0)
    db_manager.dispose()
    return {"removed_files": removed_files, "non_empty_tables": sum(1 for v in counts.values() if v > 0), **counts}


if __name__ == "__main__":
    summary = reset_workspace_data()
    print("Clean reset summary:", summary)
