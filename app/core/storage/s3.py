"""Adaptador de Object Storage compativel com AWS S3, Cloudflare R2 e outros."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
import logging
from typing import Any

import boto3
from botocore.exceptions import ClientError

from app.core.storage.base import StoredObject, normalize_storage_key
from app.exceptions import ExternalServiceError, ResourceNotFoundError

logger = logging.getLogger(__name__)


class S3ObjectStorage:
    """Persistência de objetos em bucket S3 compatível com cliente injetável para testes."""

    backend_name = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        public_base_url: str | None = None,
        client: Any | None = None,
    ) -> None:
        self.bucket = bucket.strip()
        self.region = region.strip() or "us-east-1"
        self.endpoint_url = endpoint_url.rstrip("/") if endpoint_url else None
        self.public_base_url = public_base_url.rstrip("/") if public_base_url else None
        self._client = client or boto3.client(
            "s3",
            endpoint_url=self.endpoint_url,
            region_name=self.region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> StoredObject:
        normalized = normalize_storage_key(key)
        digest = hashlib.sha256(data).hexdigest()
        try:
            self._client.put_object(
                Bucket=self.bucket,
                Key=normalized,
                Body=data,
                ContentType=content_type,
                Metadata={"sha256": digest},
            )
        except Exception as exc:
            logger.error("Erro ao gravar objeto '%s' no bucket '%s': %s", normalized, self.bucket, exc)
            raise ExternalServiceError(
                "Falha ao gravar arquivo no Object Storage S3.",
                details={"bucket": self.bucket, "key": normalized},
            ) from exc

        return StoredObject(
            key=normalized,
            size_bytes=len(data),
            sha256=digest,
            content_type=content_type,
            url=self.build_public_url(normalized),
        )

    def get_bytes(self, key: str) -> bytes:
        normalized = normalize_storage_key(key)
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=normalized)
            return bytes(resp["Body"].read())
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise ResourceNotFoundError(
                    f"Objeto '{normalized}' não encontrado no storage S3.",
                    details={"bucket": self.bucket, "key": normalized},
                ) from exc
            raise ExternalServiceError(
                "Falha ao ler arquivo do Object Storage S3.",
                details={"bucket": self.bucket, "key": normalized},
            ) from exc

    def delete(self, key: str) -> bool:
        normalized = normalize_storage_key(key)
        if not self.exists(normalized):
            return False
        self._client.delete_object(Bucket=self.bucket, Key=normalized)
        return True

    def exists(self, key: str) -> bool:
        normalized = normalize_storage_key(key)
        try:
            self._client.head_object(Bucket=self.bucket, Key=normalized)
            return True
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise ExternalServiceError(
                "Falha ao consultar objeto no storage S3.",
                details={"bucket": self.bucket, "key": normalized},
            ) from exc

    def iter_keys(self) -> Iterator[str]:
        for page in self._client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
            for item in page.get("Contents", []):
                if not item["Key"].endswith("/"):
                    yield item["Key"]

    def build_public_url(self, key: str) -> str:
        normalized = normalize_storage_key(key)
        if self.public_base_url:
            return f"{self.public_base_url}/{normalized}"
        if self.endpoint_url:
            return f"{self.endpoint_url}/{self.bucket}/{normalized}"
        return f"https://{self.bucket}.s3.{self.region}.amazonaws.com/{normalized}"

    def check_health(self) -> dict[str, Any]:
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return {"backend": self.backend_name, "healthy": True, "bucket": self.bucket}
        except Exception as exc:
            logger.warning("S3 health check failed for bucket '%s': %s", self.bucket, exc)
            return {
                "backend": self.backend_name,
                "healthy": False,
                "bucket": self.bucket,
                "error": str(exc)[:180],
            }
