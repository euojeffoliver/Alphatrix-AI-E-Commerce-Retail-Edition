"""S3 minimo em memoria, ligado por dentro do boto3: exercita o cliente de verdade, sem abrir rede."""

from __future__ import annotations

from collections.abc import Iterator
import io
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

import boto3
from botocore.awsrequest import AWSResponse


class _Raw(io.BytesIO):
    def stream(self, **_kwargs: Any) -> Iterator[bytes]:
        while part := self.read(65536):
            yield part


class FakeS3:
    url = "https://s3.teste.invalid"

    def __init__(self, bucket: str = "copias") -> None:
        self.bucket = bucket
        self.objects: dict[str, bytes] = {}
        self.parts: dict[str, dict[int, bytes]] = {}
        self.puts: list[str] = []
        self.refuse: str | None = None
        self.can_delete = True

    def client(self, *args: Any, **kwargs: Any) -> Any:
        """Entra no lugar de `boto3.client`."""
        client = boto3.session.Session().client(*args, **kwargs)
        client.meta.events.register("before-send.s3", self._send)
        return client

    def _send(self, request: Any, **_kwargs: Any) -> AWSResponse:
        body = request.body or b""
        status, content = self._answer(request, body if isinstance(body, (bytes, bytearray)) else body.read())
        headers = {"Content-Length": str(len(content)), "ETag": '"x"'}
        return AWSResponse(request.url, status, headers, _Raw(content))

    @staticmethod
    def _error(status: int, code: str) -> tuple[int, bytes]:
        return status, f"<Error><Code>{code}</Code><Message>x</Message></Error>".encode()

    def _answer(self, request: Any, body: bytes) -> tuple[int, bytes]:
        url = urlsplit(request.url)
        query = parse_qs(url.query, keep_blank_values=True)
        bucket, _, key = unquote(url.path).lstrip("/").partition("/")
        method = request.method
        if self.refuse:
            return self._error(403, self.refuse)
        if bucket != self.bucket:
            return self._error(404, "NoSuchBucket")
        if method == "GET" and not key:
            return 200, self._page(query)
        if method == "POST" and "uploads" in query:
            self.parts[key] = {}
            xml = f"<InitiateMultipartUploadResult><UploadId>{escape(key)}</UploadId></InitiateMultipartUploadResult>"
            return 200, xml.encode()
        if method == "POST" and "uploadId" in query:
            return self._store(key, b"".join(data for _n, data in sorted(self.parts.pop(key).items())))
        if method == "PUT" and "partNumber" in query:
            self.parts[key][int(query["partNumber"][0])] = bytes(body)
            return 200, b""
        if method == "PUT":
            # Envio em pedacos sem tamanho: varios servicos compativeis recusam
            assert "aws-chunked" not in str(request.headers.get("Content-Encoding", ""))
            self._store(key, bytes(body))
            return 200, b""
        if method == "DELETE":
            if not self.can_delete:
                return self._error(403, "AccessDenied")
            self.objects.pop(key, None)
            return 204, b""
        return (200, self.objects[key]) if key in self.objects else self._error(404, "NoSuchKey")

    def _store(self, key: str, content: bytes) -> tuple[int, bytes]:
        self.objects[key] = content
        self.puts.append(key)
        return 200, b"<CompleteMultipartUploadResult><ETag>x</ETag></CompleteMultipartUploadResult>"

    def _page(self, query: dict[str, list[str]]) -> bytes:
        """Paginas de 2 para provar que a lista inteira e lida."""
        names = sorted(name for name in self.objects if name.startswith(query.get("prefix", [""])[0]))
        start = int(query.get("continuation-token", ["0"])[0])
        more = len(names) > start + 2
        items = "".join(f"<Contents><Key>{escape(name)}</Key></Contents>" for name in names[start : start + 2])
        token = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else ""
        xml = f"<ListBucketResult><IsTruncated>{str(more).lower()}</IsTruncated>{token}{items}</ListBucketResult>"
        return xml.encode()
