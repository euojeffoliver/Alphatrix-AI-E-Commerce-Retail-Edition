"""Log original da loja: um arquivo por processo e por dia, em que cada linha leva um selo.

O selo depende da linha anterior e do SECRET_KEY. Quem mudar ou tirar uma linha sem a chave quebra o selo,
e o painel mostra. Nada aqui edita um arquivo: ele so cresce, e depois do prazo e apagado inteiro.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import traceback
from typing import Any, Final

from app.config import Settings
from app.logging_config import SensitiveDataFilter, redact_sensitive_text
from app.timezone_utils import now_brasilia

KEEP_DAYS: Final = 30
_MAX_FILE: Final = 10 * 1_048_576
_MAX_TOTAL: Final = 50 * 1_048_576
_MAX_MESSAGE: Final = 4000


def folder_of(settings: Settings) -> Path:
    return settings.resolved_data_dir / "logs"


def _key(settings: Settings) -> bytes:
    return hashlib.sha256(b"event-log:" + settings.secret_key.get_secret_value().encode()).digest()


def _seal(key: bytes, previous: str, body: str) -> str:
    return hmac.new(key, f"{previous}\n{body}".encode(), hashlib.sha256).hexdigest()[:32]


def _key_name(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


def day_of(moment: datetime) -> date:
    return moment.astimezone(now_brasilia().tzinfo).date()


class EventLogHandler(logging.Handler):
    """Grava cada registro assim que ele acontece, ja com senhas, telefones e e-mails escondidos."""

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.addFilter(SensitiveDataFilter())
        self._folder, self._secret = folder_of(settings), _key(settings)
        self._file: Any = None
        self._day: date | None = None
        self._previous = ""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            moment = datetime.fromtimestamp(record.created, timezone.utc)
            entry: dict[str, Any] = {
                "time": moment.isoformat(timespec="milliseconds"),
                "level": record.levelname,
                "where": f"{record.name}:{record.lineno}",
                "message": redact_sensitive_text(record.getMessage())[:_MAX_MESSAGE],
            }
            if record.exc_info and record.exc_info[0]:
                # Tipo e caminho no codigo. O texto do erro pode trazer dado de cliente e fica de fora
                entry["error"] = record.exc_info[0].__name__
                frames = traceback.extract_tb(record.exc_info[2])[-8:]
                entry["path"] = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in frames]
            self._write(day_of(moment), entry)
        except Exception:
            # Disco cheio ou pasta sem permissao nao pode derrubar o atendimento
            self.handleError(record)

    def _write(self, day: date, entry: dict[str, Any]) -> None:
        if self._file is None or day != self._day or self._file.tell() > _MAX_FILE:
            self._open(day)
            entry = {**entry, "key": _key_name(self._secret)}
        body = json.dumps(entry, ensure_ascii=False)
        seal = _seal(self._secret, self._previous, body)
        self._file.write(f"{seal} {body}\n".encode())
        self._previous = seal

    def _open(self, day: date) -> None:
        self._close_file()
        self._folder.mkdir(parents=True, exist_ok=True)
        path = self._folder / f"{day.isoformat()}_{datetime.now(timezone.utc):%H%M%S}-{secrets.token_hex(4)}.log"
        # Sem espera: a linha vai para o arquivo inteira, e so quem roda o sistema le
        self._file = open(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "ab", buffering=0)
        self._day = day
        # O nome do arquivo entra no primeiro selo: trocar um arquivo pelo outro tambem aparece
        self._previous = path.stem

    def _close_file(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def close(self) -> None:
        self.acquire()
        try:
            self._close_file()
        finally:
            self.release()
        super().close()


def start_event_log(settings: Settings) -> EventLogHandler:
    handler = EventLogHandler(settings)
    logging.getLogger().addHandler(handler)
    return handler


def stop_event_log(handler: EventLogHandler) -> None:
    logging.getLogger().removeHandler(handler)
    handler.close()


@dataclass(frozen=True)
class LogRecordLine:
    id: str
    raw: str
    time: str
    level: str
    where: str
    message: str
    error: str | None
    path: tuple[str, ...]
    # "ok", "changed" (a linha ou a anterior foi mexida) ou "unknown" (o SECRET_KEY mudou depois)
    seal: str

    @property
    def moment(self) -> datetime:
        return datetime.fromisoformat(self.time)


def read_days(settings: Settings, days: Iterable[date]) -> list[LogRecordLine]:
    """Le os arquivos dos dias pedidos, em ordem de horario. So leitura."""
    key, found = _key(settings), []
    for day in sorted(set(days)):
        for path in sorted(folder_of(settings).glob(f"{day.isoformat()}_*.log")):
            try:
                found += _read_file(path, key)
            except FileNotFoundError:  # a limpeza apagou agora
                continue
    return sorted(found, key=lambda line: line.time)


def _read_file(path: Path, key: bytes) -> list[LogRecordLine]:
    lines, previous, same_key = [], path.stem, True
    # O ultimo pedaco vem depois da ultima quebra de linha: vazio, ou uma linha ainda sendo escrita
    for number, raw in enumerate(path.read_bytes().decode("utf-8", "replace").split("\n")[:-1], start=1):
        seal, _, body = raw.partition(" ")
        try:
            entry = json.loads(body)
            if number == 1:
                same_key = entry.get("key", _key_name(key)) == _key_name(key)
            fields = {name: str(entry[name]) for name in ("time", "level", "where", "message")}
            datetime.fromisoformat(fields["time"])
        except (ValueError, KeyError, TypeError, AttributeError):
            entry = {}
            fields = {
                "time": lines[-1].time if lines else f"{path.stem[:10]}T03:00:00.000+00:00",
                "level": "ERROR", "where": "event_log", "message": raw[:_MAX_MESSAGE],
            }
        good = bool(entry) and hmac.compare_digest(seal.encode(), _seal(key, previous, body).encode())
        lines.append(
            LogRecordLine(
                id=f"{path.stem}:{number}", raw=raw, error=entry.get("error"), path=tuple(entry.get("path") or ()),
                seal="ok" if good else "changed" if same_key else "unknown", **fields,
            )
        )
        previous = seal
    return lines


def prune_event_log(settings: Settings) -> int:
    """Apaga arquivos inteiros: os antigos e, se passar do tamanho, os primeiros. Os mais novos ficam."""
    files = sorted(folder_of(settings).glob("*.log"))
    oldest_day = (now_brasilia().date() - timedelta(days=KEEP_DAYS)).isoformat()
    total, removed = sum(path.stat().st_size for path in files), 0
    for path in files[:-4]:
        if path.name[:10] >= oldest_day and total <= _MAX_TOTAL:
            break
        total -= path.stat().st_size
        path.unlink(missing_ok=True)
        removed += 1
    return removed
