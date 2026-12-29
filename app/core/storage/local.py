"""Adaptador de Object Storage em disco local (uso em desenvolvimento e testes)."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import os
from pathlib import Path
from typing import Any

from app.core.storage.base import StoredObject, normalize_storage_key
from app.exceptions import ResourceNotFoundError


class LocalObjectStorage:
    """Arquivos em uma pasta do servidor. Grava em um temporario e troca o nome: nunca sobra arquivo pela metade."""

    backend_name = "local"

    def __init__(self, root_dir: Path, *, public_prefix: str = "/storage") -> None:
        self.root_dir = Path(root_dir).resolve()
        self.public_prefix = public_prefix.rstrip("/")

    def _resolve_target(self, key: str) -> tuple[str, Path]:
        normalized = normalize_storage_key(key)
        target = (self.root_dir / normalized).resolve()
        if self.root_dir not in target.parents:
            raise ValueError("Destino fora do diretorio autorizado de storage.")
        return normalized, target

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        normalized, target = self._resolve_target(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(data).hexdigest()

        tmp_path = target.with_name(f".{target.name}.{digest[:8]}.tmp")
        tmp_path.write_bytes(data)
        os.replace(tmp_path, target)

        return StoredObject(
            key=normalized,
            size_bytes=len(data),
            sha256=digest,
            content_type=content_type,
            url=self.build_public_url(normalized),
        )

    def get_bytes(self, key: str) -> bytes:
        normalized, target = self._resolve_target(key)
        if not target.is_file():
            raise ResourceNotFoundError(
                f"Objeto '{normalized}' não encontrado no storage local.",
                details={"key": normalized},
            )
        return target.read_bytes()

    def delete(self, key: str) -> bool:
        _normalized, target = self._resolve_target(key)
        if not target.exists():
            return False
        target.unlink()
        return True

    def exists(self, key: str) -> bool:
        _normalized, target = self._resolve_target(key)
        return target.is_file()

    def iter_keys(self) -> Iterator[str]:
        for path in self.root_dir.rglob("*"):
            # Os que comecam com ponto sao gravacoes pela metade
            if path.is_file() and not path.is_symlink() and not path.name.startswith("."):
                yield path.relative_to(self.root_dir).as_posix()

    def build_public_url(self, key: str) -> str:
        normalized = normalize_storage_key(key)
        return f"{self.public_prefix}/{normalized}"

    def check_health(self) -> dict[str, Any]:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        writable = self.root_dir.is_dir() and os.access(self.root_dir, os.W_OK)
        return {"backend": self.backend_name, "healthy": writable}
