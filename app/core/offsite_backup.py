"""Copia do backup fora do servidor, pela linha de comando.

Uso:
    python -m app.core.offsite_backup generate-key          # cria a chave que cifra as copias
    python -m app.core.offsite_backup send                  # faz um backup agora, envia e confere
    python -m app.core.offsite_backup list                  # mostra as copias que estao fora
    python -m app.core.offsite_backup download [COPIA]      # baixa e abre; sem nome, a mais nova
    python -m app.core.offsite_backup restore-files PASTA   # devolve imagens e PDFs da pasta baixada
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import subprocess
import sys

from boto3.exceptions import Boto3Error
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import Fernet

from app.config import Settings, get_settings
from app.exceptions import AlphatrixBaseError
from app.services import offsite_backup_service as offsite
from app.services.backup_service import create_backup


def _send(settings: Settings) -> str:
    from app.database.session import create_database_manager

    offsite.OffsiteStore(settings)  # recusa logo se faltar configuracao
    manager = create_database_manager(settings)
    try:
        with manager.session_factory() as db:
            dump = create_backup(settings)
            if not offsite.deliver(db, settings, dump):
                raise RuntimeError(offsite.overview(db, settings)["message"])
            return f"Copia {dump.stem} enviada e conferida, com {offsite.overview(db, settings)['files']} arquivos."
    finally:
        manager.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("generate-key", "send", "list", "download", "restore-files"))
    parser.add_argument("target", nargs="?", help="Nome da copia ou pasta baixada")
    args = parser.parse_args(argv)
    if args.command == "generate-key":
        print(Fernet.generate_key().decode("ascii"))
        return 0
    if args.command == "restore-files" and not args.target:
        parser.error("informe a pasta criada pelo download")

    settings = get_settings()
    try:
        if args.command == "send":
            print(_send(settings))
        elif args.command == "list":
            print("\n".join(offsite.OffsiteStore(settings).copies()) or "Nenhuma copia fora do servidor.")
        elif args.command == "download":
            print(offsite.download_backup(settings, copy=args.target))
        else:
            print(f"{offsite.restore_files(settings, Path(args.target))} arquivos devolvidos.")
    except (AlphatrixBaseError, Boto3Error, BotoCoreError, ClientError, OSError, ValueError) as exc:
        print(offsite.explain(exc), file=sys.stderr)
        return 1
    except (RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
