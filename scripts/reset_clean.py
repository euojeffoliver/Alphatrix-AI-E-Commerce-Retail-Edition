"""Limpa dados locais (SQLite, Wuzapi dbdata, PDFs, vetores FAISS, uploads, objetos e caches) para iniciar 100% zerado."""

from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile

from sqlalchemy import inspect, text

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from app.config import Settings, get_settings
from app.database.session import create_database_manager


def _wipe_dir_contents(directory: Path) -> int:
    """Remove todos os arquivos e subpastas gerados em runtime, preservando apenas .gitkeep."""
    removed = 0
    if not directory.exists():
        return 0
    for item in directory.iterdir():
        if item.name == ".gitkeep":
            continue
        if item.is_dir():
            removed += sum(1 for child in item.rglob("*") if child.is_file())
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
            removed += 1
    return removed


def _wipe_workspace_caches(root: Path) -> int:
    removed = 0
    skip_roots = {root / ".git", root / ".venv", root / "venv"}
    for cache_dir in list(root.rglob("__pycache__")) + [root / ".pytest_cache", root / ".mypy_cache", root / ".ruff_cache"]:
        if not cache_dir.exists():
            continue
        if any(skip == cache_dir or skip in cache_dir.parents for skip in skip_roots):
            continue
        shutil.rmtree(cache_dir, ignore_errors=True)
        removed += 1

    for ds_file in root.rglob(".DS_Store"):
        if any(skip in ds_file.parents for skip in skip_roots):
            continue
        ds_file.unlink(missing_ok=True)
        removed += 1
    return removed


def reset_workspace_data() -> dict[str, int]:
    """Apaga banco, arquivos, sessao do WhatsApp e caches, e confere se o banco novo nasce certo."""
    settings = get_settings()
    if not settings.database_url.startswith("sqlite"):
        raise SystemExit("Nada foi apagado: a loja usa PostgreSQL, e esta limpeza só conhece o SQLite.")
    settings.ensure_directories()
    (settings.resolved_data_dir / "objects").mkdir(parents=True, exist_ok=True)

    removed_files = 0
    for directory in (
        settings.resolved_documents_dir,
        settings.resolved_vector_store_dir,
        settings.resolved_uploads_dir,
        settings.resolved_data_dir / "objects",
        settings.resolved_data_dir / "storage",
        settings.resolved_data_dir / "backups",
        settings.resolved_data_dir / "logs",
        settings.resolved_data_dir / "wuzapi" / "dbdata",
    ):
        removed_files += _wipe_dir_contents(directory)

    for pattern in ("*.db", "*.db-*", "*.sqlite", "*.sqlite3", "*.log", "*.tmp", "*.bak", "*.rdb"):
        for db_file in settings.resolved_data_dir.rglob(pattern):
            if db_file.is_file():
                db_file.unlink(missing_ok=True)
                removed_files += 1

    removed_caches = _wipe_workspace_caches(BASE_DIR)

    # Valida que a inicializacao do schema nasce com 0 registros em todas as tabelas usando diretorio temporario descartavel
    counts: dict[str, int] = {}
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        verify_settings = Settings(
            _env_file=None,
            app_env="testing",
            database_url=f"sqlite:///{(tmp_path / 'verify_clean.db').resolve()}",
            data_dir=tmp_path,
            documents_dir=tmp_path / "documents",
            vector_store_dir=tmp_path / "vector_store",
            uploads_dir=tmp_path / "uploads",
        )
        db_manager = create_database_manager(verify_settings)
        db_manager.init_db()
        with db_manager.engine.connect() as conn:
            for table in sorted(inspect(db_manager.engine).get_table_names()):
                counts[table] = int(conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0)
        db_manager.dispose()

    return {
        "removed_files": removed_files,
        "removed_caches": removed_caches,
        "verified_tables": len(counts),
        "non_empty_tables": sum(1 for v in counts.values() if v > 0),
    }


if __name__ == "__main__":
    summary = reset_workspace_data()
    print("Clean reset summary:", summary)
