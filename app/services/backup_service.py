"""Backup diario do banco: SQLite pela API de backup, PostgreSQL pelo pg_dump, com retencao."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import WebhookProcessedEvent
from app.exceptions import ExternalServiceError
from app.timezone_utils import now_brasilia

logger = logging.getLogger(__name__)

_PREFIX = "auto_"


def backup_dir(settings: Settings) -> Path:
    return settings.resolved_data_dir / "backups"


def _backup_sqlite(source: Path, destination: Path) -> None:
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ExternalServiceError("O backup do banco saiu com defeito.")
    finally:
        dst.close()
        src.close()


def _backup_postgres(settings: Settings, destination: Path) -> None:
    binary = shutil.which("pg_dump")
    if binary is None:
        raise ExternalServiceError("pg_dump não está instalado neste servidor.")
    url = make_url(settings.database_url)
    env = {
        **os.environ,
        "PGHOST": url.host or "",
        "PGPORT": str(url.port or 5432),
        "PGUSER": url.username or "",
        # Pela variavel, a senha nao aparece na lista de processos
        "PGPASSWORD": url.password or "",
        "PGDATABASE": url.database or "",
    }
    subprocess.run(  # noqa: S603 — binario resolvido e argumentos fixos
        [binary, "--format=custom", "--no-owner", f"--file={destination}"],
        env=env,
        check=True,
        capture_output=True,
        timeout=900,
    )


def create_backup(settings: Settings) -> Path:
    """Cria o arquivo com nome provisorio e so o renomeia quando esta inteiro."""
    folder = backup_dir(settings)
    folder.mkdir(parents=True, exist_ok=True)
    url = make_url(settings.database_url)
    is_sqlite = url.get_backend_name() == "sqlite"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    final = folder / f"{_PREFIX}{stamp}.{'db' if is_sqlite else 'dump'}"
    partial = final.with_suffix(".partial")
    # Tem dados de clientes: so o dono do processo le
    partial.touch(mode=0o600)
    try:
        if is_sqlite:
            _backup_sqlite(Path(url.database or ""), partial)
        else:
            _backup_postgres(settings, partial)
        partial.replace(final)
    finally:
        partial.unlink(missing_ok=True)
    return final


def list_backups(settings: Settings) -> list[Path]:
    """Mais novo primeiro; so os automaticos, para a limpeza nunca apagar um backup manual."""
    folder = backup_dir(settings)
    return sorted((p for p in folder.glob(f"{_PREFIX}*") if p.suffix in {".db", ".dump"}), reverse=True)


def run_daily_backup(db: Session, settings: Settings) -> Path | None:
    """Uma vez por dia, a partir das 3h de Brasilia."""
    if settings.backup_keep_days <= 0 or now_brasilia().hour < 3:
        return None
    today = now_brasilia().strftime("%Y-%m-%d")
    claim = WebhookProcessedEvent(provider="store_task", event_id=f"backup:{today}", payload_hash="")
    if db.scalar(select(WebhookProcessedEvent.id).filter_by(provider="store_task", event_id=claim.event_id)):
        return None
    db.add(claim)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    try:
        created = create_backup(settings)
    except (OSError, sqlite3.Error, subprocess.SubprocessError, ExternalServiceError) as exc:
        # Libera a vez para tentar de novo na proxima volta; o painel mostra o ultimo que deu certo
        db.delete(claim)
        db.commit()
        logger.error("Backup automatico falhou (%s)", type(exc).__name__)
        return None
    for old in list_backups(settings)[settings.backup_keep_days :]:
        old.unlink(missing_ok=True)
    logger.info("Backup automatico criado: %s", created.name)
    return created
