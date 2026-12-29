"""Contrato e tipos comuns de Object Storage (disco local ou S3)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Protocol


@dataclass(frozen=True)
class StoredObject:
    """Metadados imutaveis de um objeto gravado no storage."""

    key: str
    size_bytes: int
    sha256: str
    content_type: str
    url: str


def normalize_storage_key(raw_key: str) -> str:
    """Recusa `..` e barra no comeco, para ninguem gravar fora da pasta."""
    stripped = (raw_key or "").strip()
    if not stripped or "\x00" in stripped or stripped.startswith(("/", "\\")):
        raise ValueError("Chave de storage invalida, vazia ou absoluta.")
    cleaned = stripped.replace("\\", "/")
    parts = PurePosixPath(cleaned).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Chave de storage insegura: '{raw_key}'.")
    return "/".join(parts)


class ObjectStorage(Protocol):
    """Protocolo unico de armazenamento de midias e documentos."""

    backend_name: str

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject: ...

    def get_bytes(self, key: str) -> bytes: ...

    def delete(self, key: str) -> bool: ...

    def exists(self, key: str) -> bool: ...

    def iter_keys(self) -> Iterator[str]: ...

    def build_public_url(self, key: str) -> str: ...

    def check_health(self) -> dict[str, Any]: ...
