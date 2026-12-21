"""Camada de armazenamento de objetos (local e S3/MinIO)."""

from app.core.storage.base import ObjectStorage, StoredObject, normalize_storage_key
from app.core.storage.factory import build_object_storage
from app.core.storage.local import LocalObjectStorage
from app.core.storage.s3 import S3ObjectStorage

__all__ = [
    "ObjectStorage",
    "StoredObject",
    "LocalObjectStorage",
    "S3ObjectStorage",
    "build_object_storage",
    "normalize_storage_key",
]
