"""Leitura de uploads em blocos com teto de tamanho para evitar pico de memoria."""

from __future__ import annotations

from fastapi import UploadFile

from app.exceptions import DomainValidationError

_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB por iteracao


async def read_upload_bounded(upload: UploadFile, *, max_bytes: int) -> bytes:
    """Le o arquivo em pedacos e aborta assim que ultrapassar `max_bytes`."""
    chunks: list[bytes] = []
    total = 0

    while True:
        chunk = await upload.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            max_mb = round(max_bytes / (1024 * 1024), 2)
            raise DomainValidationError(
                f"Uploaded file exceeds the maximum allowed size of {max_mb} MB",
                details={"max_size_bytes": max_bytes},
            )
        chunks.append(chunk)

    return b"".join(chunks)
