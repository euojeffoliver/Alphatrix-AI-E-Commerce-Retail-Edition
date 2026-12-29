"""Fabrica de Object Storage escolhendo S3 ou disco local via Settings."""

from __future__ import annotations

from typing import Any

from app.config import Settings
from app.core.storage.base import ObjectStorage
from app.core.storage.local import LocalObjectStorage
from app.core.storage.s3 import S3ObjectStorage


def build_object_storage(
    settings: Settings,
    *,
    s3_client_override: Any | None = None,
) -> ObjectStorage:
    """Instancia S3ObjectStorage quando configurado, ou LocalObjectStorage como padrao."""
    if settings.storage_backend == "s3":
        return S3ObjectStorage(
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key.get_secret_value() if settings.s3_access_key else None,
            secret_key=settings.s3_secret_key.get_secret_value() if settings.s3_secret_key else None,
            # A loja entrega as fotos: o bucket fica privado e a CSP so aceita imagens daqui
            public_base_url=settings.s3_public_base_url or "/storage",
            client=s3_client_override,
        )
    return LocalObjectStorage(settings.resolved_data_dir / "objects")
