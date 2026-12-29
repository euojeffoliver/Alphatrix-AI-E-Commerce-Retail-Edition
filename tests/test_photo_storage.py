"""As fotos no disco do servidor, ou em um bucket privado, sempre entregues pela propria loja."""

from __future__ import annotations

import io
from pathlib import Path

from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.core.storage import LocalObjectStorage, S3ObjectStorage, build_object_storage
from scripts.create_prod_env import DEPLOY_DIR, build_env


class PrivateBucket:
    """Guarda em memoria. Nao tem endereco publico, como um bucket fechado."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, *, Key: str, Body: bytes, **_: object) -> None:  # noqa: N803
        self.objects[Key] = Body

    def get_object(self, *, Key: str, **_: object) -> dict[str, io.BytesIO]:  # noqa: N803
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_a_new_server_starts_with_photos_on_disk(tmp_path: Path) -> None:
    text = build_env((DEPLOY_DIR / ".env.prod.example").read_text(encoding="utf-8"), "loja.teste.com.br")
    env = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#"))
    values = {name.lower(): value.strip('"') for name, value in env.items()}
    values.pop("data_encryption_keys_file")
    settings = Settings(_env_file=None, **{**values, "data_dir": tmp_path})
    assert settings.app_env == "production"
    assert isinstance(build_object_storage(settings), LocalObjectStorage)


def test_photos_are_kept_by_the_browser_and_previews_are_not(seeded_client: TestClient) -> None:
    storage = seeded_client.app.state.object_storage
    storage.put_bytes("products/1/original/foto.png", b"png")
    storage.put_bytes("website/logos/logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>")
    storage.put_bytes("website/logo_proposals/ideia.png", b"png")

    photo = seeded_client.get("/storage/products/1/original/foto.png")
    assert photo.status_code == 200 and photo.headers["cache-control"] == "public, max-age=86400"
    # SVG pode carregar script: aberto sozinho, fica preso
    svg = seeded_client.get("/storage/website/logos/logo.svg")
    assert svg.headers["content-security-policy"].startswith("sandbox; default-src 'none'")
    assert svg.headers["x-content-type-options"] == "nosniff"
    # Logotipo ainda nao aprovado so aparece para a equipe
    assert seeded_client.get("/storage/website/logo_proposals/ideia.png").status_code == 401


@pytest.mark.parametrize("key", ["products/1/ai/foto.png", "website/logos/logo.png"])
def test_an_external_bucket_can_stay_private(seeded_client: TestClient, key: str) -> None:
    settings = Settings(_env_file=None, app_env="testing", storage_backend="s3", s3_endpoint_url="https://s3.exemplo.com")
    storage = build_object_storage(settings, s3_client_override=PrivateBucket())
    assert isinstance(storage, S3ObjectStorage)
    url = storage.put_bytes(key, b"foto").url
    assert url == f"/storage/{key}"

    seeded_client.app.state.object_storage = storage
    assert seeded_client.get(url).content == b"foto"
