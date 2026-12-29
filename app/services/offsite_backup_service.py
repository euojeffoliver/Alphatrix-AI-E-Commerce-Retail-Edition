"""Copia do backup fora do servidor, em um armazenamento compativel com S3, sempre cifrada antes de sair.

Cada copia leva o banco, a lista de arquivos e as chaves de criptografia da loja. Imagens e PDFs sobem uma
vez so. Quem tem o armazenamento sem a OFFSITE_BACKUP_KEY nao le nada.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import io
import json
import logging
import mimetypes
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, BinaryIO, Protocol

import boto3
from boto3.exceptions import Boto3Error
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.core.storage import ObjectStorage, build_object_storage, normalize_storage_key
from app.exceptions import AlphatrixBaseError, ExternalServiceError, ResourceNotFoundError
from app.services.backup_service import backup_dir, list_backups
from app.services.owner_alerts import notify_owner
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.task_claims import claim_task
from app.timezone_utils import now_brasilia

logger = logging.getLogger(__name__)

STATE_KEY = "offsite_backup"
STATE_DEFAULTS: dict[str, Any] = {"name": "", "sent_at": None, "files": 0, "error": None}
_LATE_AFTER = timedelta(days=2)

_COPIES = "backups/"
_FILES = "arquivos/"
_DATABASE = "banco"
_CONTENTS = "conteudo"

_MAGIC = b"AXB1"
_CHUNK = 1024 * 1024
_TAG = 16
_ERRORS = (OSError, BotoCoreError, ClientError, Boto3Error, AlphatrixBaseError, ValueError)
_running = threading.Lock()


# Cifra: blocos AES-256-GCM com contador e marca de fim, para notar corte, troca ou alteracao


class _Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def _derive(key: bytes, *, salt: bytes, purpose: str) -> bytes:
    return HKDF(SHA256(), 32, salt, b"alphatrix-offsite-v1:" + purpose.encode("utf-8")).derive(key)


def _read_full(source: _Readable, size: int) -> bytes:
    """A rede pode entregar menos do que foi pedido."""
    parts, missing = [], size
    while missing and (part := source.read(missing)):
        parts.append(part)
        missing -= len(part)
    return b"".join(parts)


def _blocks(source: _Readable, size: int) -> Iterator[tuple[bytes, bytes]]:
    """Blocos numerados; o ultimo leva a marca de fim, entao faltar um pedaco nunca passa despercebido."""
    current, index = _read_full(source, size), 0
    while True:
        following = _read_full(source, size)
        yield index.to_bytes(11, "big") + (b"\x00" if following else b"\x01"), current
        if not following:
            return
        current, index = following, index + 1


def encrypt_stream(source: _Readable, target: BinaryIO, *, key: bytes, name: str) -> None:
    """O nome entra na cifra: uma copia antiga nao pode ser apresentada no lugar de outra."""
    salt = os.urandom(16)
    cipher = AESGCM(_derive(key, salt=salt, purpose=name))
    target.write(_MAGIC + salt)
    for nonce, block in _blocks(source, _CHUNK):
        target.write(cipher.encrypt(nonce, block, None))


def decrypt_stream(source: _Readable, target: BinaryIO, *, key: bytes, name: str) -> None:
    header = _read_full(source, len(_MAGIC) + 16)
    if header[:4] != _MAGIC:
        raise ExternalServiceError("Este arquivo não é uma cópia feita por esta loja.")
    cipher = AESGCM(_derive(key, salt=header[4:], purpose=name))
    try:
        for nonce, block in _blocks(source, _CHUNK + _TAG):
            target.write(cipher.decrypt(nonce, block, None))
    except InvalidTag:
        raise ExternalServiceError("A cópia está incompleta, foi alterada ou a chave é outra.") from None


# Armazenamento externo


class OffsiteStore:
    """Bucket do cliente. So trafega conteudo ja cifrado."""

    def __init__(self, settings: Settings) -> None:
        if settings.offsite_backup_problems:
            raise ExternalServiceError(f"Falta configurar no servidor: {', '.join(settings.offsite_backup_problems)}.")
        assert settings.offsite_backup_key and settings.offsite_backup_access_key and settings.offsite_backup_secret_key
        self.key = base64.urlsafe_b64decode(settings.offsite_backup_key.get_secret_value())
        self.bucket = settings.offsite_backup_bucket or ""
        self._work_dir = backup_dir(settings)
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.offsite_backup_endpoint_url,
            region_name=settings.offsite_backup_region,
            aws_access_key_id=settings.offsite_backup_access_key.get_secret_value(),
            aws_secret_access_key=settings.offsite_backup_secret_key.get_secret_value(),
            config=Config(
                connect_timeout=10,
                read_timeout=60,
                retries={"max_attempts": 3, "mode": "standard"},
                # Nem todo servico compativel aceita a soma de verificacao nova da AWS; a cifra ja confere
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def file_id(self, content: bytes) -> str:
        """Mesmo conteudo, mesmo nome: o arquivo sobe uma vez, e o nome nao revela qual e."""
        secret = _derive(self.key, salt=b"", purpose="nomes")
        return _FILES + hmac.new(secret, content, hashlib.sha256).hexdigest()

    def names(self, prefix: str) -> set[str]:
        pages = self._client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix)
        return {item["Key"] for page in pages for item in page.get("Contents", [])}

    def send(self, name: str, source: _Readable) -> None:
        self._work_dir.mkdir(parents=True, exist_ok=True)
        # TemporaryFile so o dono le, e some sozinho se o processo cair
        with tempfile.TemporaryFile(dir=self._work_dir) as sealed:
            encrypt_stream(source, sealed, key=self.key, name=name)
            sealed.seek(0)
            self._client.upload_fileobj(sealed, self.bucket, name)

    def fetch(self, name: str, target: BinaryIO) -> None:
        body = self._client.get_object(Bucket=self.bucket, Key=name)["Body"]
        try:
            decrypt_stream(body, target, key=self.key, name=name)
        finally:
            body.close()

    def delete(self, name: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=name)

    def copies(self) -> list[str]:
        """Copias inteiras, da mais nova para a mais antiga. O banco sobe por ultimo e marca o fim."""
        suffix = f"/{_DATABASE}"
        return sorted(
            (name[len(_COPIES) : -len(suffix)] for name in self.names(_COPIES) if name.endswith(suffix)), reverse=True
        )


class _HashWriter(io.RawIOBase):
    """Recebe a copia baixada so para conferir, sem ocupar disco."""

    def __init__(self) -> None:
        self.digest = hashlib.sha256()

    def writable(self) -> bool:
        return True

    def write(self, data: Any, /) -> int:
        self.digest.update(data)
        return len(data)


def _store_files(settings: Settings, storage: ObjectStorage) -> Iterator[tuple[str, bytes]]:
    for key in sorted(storage.iter_keys()):
        try:
            yield f"objects/{key}", storage.get_bytes(key)
        except ResourceNotFoundError:
            continue  # apagado enquanto a copia era feita
    documents = settings.resolved_documents_dir
    for path in sorted(documents.rglob("*")) if documents.is_dir() else []:
        if path.is_file() and not path.is_symlink() and not path.name.startswith("."):
            yield f"documents/{path.relative_to(documents).as_posix()}", path.read_bytes()


def send_backup(settings: Settings, dump: Path, *, storage: ObjectStorage | None = None) -> int:
    """Envia o banco, os arquivos novos e as chaves, baixa o banco de volta e confere. Devolve quantos arquivos."""
    store = OffsiteStore(settings)
    already_there = store.names(_FILES)
    files: dict[str, str] = {}
    for path, content in _store_files(settings, storage or build_object_storage(settings)):
        name = store.file_id(content)
        if name not in already_there:
            store.send(name, io.BytesIO(content))
            already_there.add(name)
        files[path] = name

    contents = {
        "database": dump.name,
        "files": files,
        # Sem elas, telefones, tokens e 2FA do banco nao voltam
        "data_encryption_keys": settings.data_encryption_key_list,
        "secret_key": settings.secret_key.get_secret_value(),
    }
    store.send(f"{_COPIES}{dump.stem}/{_CONTENTS}", io.BytesIO(json.dumps(contents).encode("utf-8")))
    database = f"{_COPIES}{dump.stem}/{_DATABASE}"
    with dump.open("rb") as source:
        store.send(database, source)
    with dump.open("rb") as source:
        expected = hashlib.file_digest(source, "sha256").digest()
    check = _HashWriter()
    store.fetch(database, check)  # type: ignore[arg-type]
    if check.digest.digest() != expected:
        raise ExternalServiceError("A cópia externa não ficou igual ao backup.")
    _delete_old(store, settings.offsite_backup_keep)
    return len(files)


def _delete_old(store: OffsiteStore, keep: int) -> None:
    if keep <= 0:
        return
    try:
        for copy in store.copies()[keep:]:
            # O banco primeiro: sem ele a copia ja nao conta como inteira
            store.delete(f"{_COPIES}{copy}/{_DATABASE}")
            store.delete(f"{_COPIES}{copy}/{_CONTENTS}")
    except _ERRORS as exc:
        # Normal quando a chave nao pode apagar. A copia nova ja esta la
        logger.warning("Copia externa antiga nao foi apagada (%s)", type(exc).__name__)


def explain(exc: BaseException) -> str:
    """Motivo que o gestor entende, sem endereco nem chave."""
    if isinstance(exc, AlphatrixBaseError):
        return exc.message
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in {"NoSuchBucket", "404"}:
            return "O espaço configurado não existe no serviço de armazenamento."
        if code in {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "Unauthorized", "401", "403"}:
            return "O serviço de armazenamento recusou as chaves de acesso."
    if isinstance(exc, (BotoCoreError, Boto3Error, ClientError)):
        return "O serviço de armazenamento não respondeu como esperado."
    return "Não foi possível ler o backup ou gravar no disco do servidor."


# Rotina diaria


def _next_to_send(db: Session, settings: Settings) -> Path | None:
    """O backup mais novo, se ainda nao saiu. Tenta no maximo uma vez por hora."""
    if settings.offsite_backup_status != "on":
        return None
    newest = next(iter(list_backups(settings)), None)
    if newest is None or newest.name == get_panel_setting(db, STATE_KEY, STATE_DEFAULTS)["name"]:
        return None
    return newest if claim_task(db, f"offsite:{newest.stem}:{now_brasilia():%Y-%m-%d-%H}") else None


def deliver(db: Session, settings: Settings, dump: Path) -> bool:
    # O envio pode demorar: nao segura conexao nem transacao do banco enquanto isso
    db.commit()
    try:
        files = send_backup(settings, dump)
    except _ERRORS as exc:
        logger.error("Copia externa do backup falhou (%s)", type(exc).__name__)
        set_panel_setting(db, STATE_KEY, {"error": explain(exc)})
        db.commit()
        return False
    sent = {"name": dump.name, "sent_at": datetime.now(timezone.utc).isoformat(), "files": files, "error": None}
    set_panel_setting(db, STATE_KEY, sent)
    db.commit()
    logger.info("Copia externa do backup enviada: %s", dump.name)
    return True


def send_newest_in_background(db: Session, settings: Settings) -> threading.Thread | None:
    """Em outra thread: a primeira copia leva todas as imagens e nao pode parar as demais tarefas."""
    if _running.locked() or (dump := _next_to_send(db, settings)) is None:
        return None
    new_session = sessionmaker(bind=db.get_bind(), autoflush=False, expire_on_commit=False)

    def work() -> None:
        with _running:
            try:
                with new_session() as own:
                    deliver(own, settings, dump)
            except Exception as exc:
                logger.error("Copia externa do backup falhou (%s)", type(exc).__name__)

    thread = threading.Thread(target=work, name="offsite-backup", daemon=True)
    thread.start()
    return thread


def overview(db: Session, settings: Settings) -> dict[str, Any]:
    """Situacao para o painel: `message` so existe quando alguem precisa agir."""
    state = get_panel_setting(db, STATE_KEY, STATE_DEFAULTS)
    sent_at = datetime.fromisoformat(state["sent_at"]) if state["sent_at"] else None
    status, message = "ok", None
    if settings.offsite_backup_status == "off":
        status = "off"
        message = (
            "O backup fica só neste servidor. Se o disco se perder, ele vai junto. "
            "Peça a quem cuida do servidor para ligar a cópia fora dele."
        )
    elif settings.offsite_backup_status == "incomplete":
        status = "incomplete"
        message = f"A cópia fora do servidor não está saindo. Falta configurar: {', '.join(settings.offsite_backup_problems)}."
    elif state["error"]:
        status = "failed"
        message = f"A última cópia para fora do servidor falhou. {state['error']} O sistema tenta de novo a cada hora."
    elif sent_at is None:
        status, message = "waiting", "A primeira cópia para fora do servidor ainda não saiu."
    elif datetime.now(timezone.utc) - sent_at > _LATE_AFTER:
        status, message = "late", "Faz mais de 2 dias que nenhuma cópia sai do servidor. Avise quem cuida dele."
    return {"status": status, "sent_at": state["sent_at"], "files": state["files"], "message": message}


def warn_owner_if_late(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> bool:
    """Um aviso por dia, em horario comercial, quando a copia parou de sair."""
    now = now_brasilia()
    if settings.offsite_backup_status == "off" or not 9 <= now.hour < 20:
        return False
    current = overview(db, settings)
    recent = current["sent_at"] and datetime.now(timezone.utc) - datetime.fromisoformat(current["sent_at"]) <= _LATE_AFTER
    if current["status"] in {"ok", "waiting"} or recent or not claim_task(db, f"offsite_alert:{now:%Y-%m-%d}"):
        return False
    notify_owner(
        db,
        settings,
        subject="O backup não está saindo do servidor",
        body=f"{current['message']}\n\nEnquanto isso, um problema no servidor pode levar a loja e o backup juntos.",
        wuzapi_transport=wuzapi_transport,
    )
    return True


# Volta


def _private_file(path: Path) -> BinaryIO:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def download_backup(settings: Settings, *, copy: str | None = None) -> Path:
    """Baixa e abre uma copia em uma pasta nova. Nao mexe na loja."""
    store = OffsiteStore(settings)
    available = store.copies()
    chosen = copy or next(iter(available), None)
    if chosen is None or chosen not in available:
        raise ResourceNotFoundError("Cópia não encontrada no armazenamento externo.")
    buffer = io.BytesIO()
    store.fetch(f"{_COPIES}{chosen}/{_CONTENTS}", buffer)
    contents = json.loads(buffer.getvalue())

    folder = backup_dir(settings) / f"restauracao_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    folder.mkdir(parents=True, mode=0o700)
    with _private_file(folder / f"banco{Path(contents['database']).suffix}") as target:
        store.fetch(f"{_COPIES}{chosen}/{_DATABASE}", target)
    for path, name in contents["files"].items():
        with _private_file(folder / "arquivos" / normalize_storage_key(path)) as target:
            store.fetch(name, target)
    with _private_file(folder / "data_encryption_keys") as target:
        target.write("\n".join(contents["data_encryption_keys"]).encode("utf-8"))
    with _private_file(folder / "secret_key") as target:
        target.write(contents["secret_key"].encode("utf-8"))
    return folder


def restore_files(settings: Settings, folder: Path, *, storage: ObjectStorage | None = None) -> int:
    """Devolve imagens e PDFs baixados. O que tem o mesmo nome e substituido; nada e apagado."""
    target = storage or build_object_storage(settings)
    root, count = folder / "arquivos", 0
    if not root.is_dir():
        raise ResourceNotFoundError("Esta pasta não é uma cópia baixada.")
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        kind, _, key = path.relative_to(root).as_posix().partition("/")
        if kind == "objects":
            mime = "image/webp" if path.suffix.lower() == ".webp" else mimetypes.guess_type(path.name)[0]
            target.put_bytes(key, path.read_bytes(), content_type=mime or "application/octet-stream")
        elif kind == "documents":
            document = settings.resolved_documents_dir / normalize_storage_key(key)
            document.parent.mkdir(parents=True, exist_ok=True)
            document.write_bytes(path.read_bytes())
        else:
            continue
        count += 1
    return count
