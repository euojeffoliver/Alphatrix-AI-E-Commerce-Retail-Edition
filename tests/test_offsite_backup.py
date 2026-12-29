"""Backup fora do servidor: sai cifrado, volta inteiro e avisa quando para de sair."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from types import SimpleNamespace

from cryptography.fernet import Fernet
from pydantic import SecretStr
import pytest
from sqlalchemy import select

from app.config import Settings
from app.core import offsite_backup as cli
from app.core.storage import S3ObjectStorage, build_object_storage
from app.database.models import Order
from app.database.session import create_database_manager
from app.exceptions import AlphatrixBaseError, ExternalServiceError
from app.services import backup_service
from app.services import offsite_backup_service as offsite
from app.services.panel_settings_service import set_panel_setting
from app.services.store_maintenance import run_store_maintenance
from tests.fake_s3 import FakeS3
from tests.seed_fixtures import login_admin_with_2fa, unlock_security
from tests.test_cart_survives_payment import Store, store  # noqa: F401

PHONE = "11987651234"
IMAGE = b"\xff\xd8foto do produto"


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    server = FakeS3()
    monkeypatch.setattr(offsite, "boto3", SimpleNamespace(client=server.client))
    return server


@pytest.fixture
def shop(store: Store, s3: FakeS3, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Store:  # noqa: F811
    """Loja com um pedido, uma imagem e um PDF, ligada ao armazenamento de teste."""
    settings = store.settings
    for name, value in {
        "data_dir": tmp_path / "data",
        "documents_dir": tmp_path / "data" / "documents",
        "offsite_backup_endpoint_url": s3.url,
        "offsite_backup_bucket": s3.bucket,
        "offsite_backup_access_key": SecretStr("teste-acesso"),
        "offsite_backup_secret_key": SecretStr("teste-segredo"),
        "offsite_backup_key": SecretStr(Fernet.generate_key().decode()),
    }.items():
        monkeypatch.setattr(settings, name, value)
    store.add(1)
    order = store.checkout(fulfillment_mode="store_pickup", payment_method="pickup_pix", customer_phone=PHONE)
    assert order.status_code == 201, order.text
    build_object_storage(settings).put_bytes("products/1/foto.jpg", IMAGE, content_type="image/jpeg")
    settings.resolved_documents_dir.mkdir(parents=True, exist_ok=True)
    (settings.resolved_documents_dir / "catálogo.pdf").write_bytes(b"%PDF tabela")
    return store


def _send(shop: Store) -> Path:
    dump = backup_service.create_backup(shop.settings)
    offsite.send_backup(shop.settings, dump)
    return dump


def _state(shop: Store) -> dict[str, object]:
    with shop.db() as db:
        return offsite.overview(db, shop.settings)


# --- Cifra ---


@pytest.mark.parametrize("size", [0, 1, offsite._CHUNK - 1, offsite._CHUNK, offsite._CHUNK * 2 + 7])
def test_every_size_comes_back_equal(size: int) -> None:
    key, content, sealed, opened = os.urandom(32), os.urandom(size), io.BytesIO(), io.BytesIO()
    offsite.encrypt_stream(io.BytesIO(content), sealed, key=key, name="a")
    offsite.decrypt_stream(io.BytesIO(sealed.getvalue()), opened, key=key, name="a")
    assert opened.getvalue() == content


def test_cut_changed_or_swapped_copy_is_refused() -> None:
    key, sealed = os.urandom(32), io.BytesIO()
    offsite.encrypt_stream(io.BytesIO(os.urandom(offsite._CHUNK * 2)), sealed, key=key, name="hoje")
    good = sealed.getvalue()
    block = offsite._CHUNK + offsite._TAG
    changed = bytearray(good)
    changed[-1] ^= 1
    reordered = good[:20] + good[20 + block :] + good[20 : 20 + block]
    for data, used_key, name in (
        (good[: 20 + block], key, "hoje"),  # faltou o ultimo pedaco
        (bytes(changed), key, "hoje"),
        (reordered, key, "hoje"),
        (good, key, "ontem"),  # copia antiga com nome de nova
        (good, os.urandom(32), "hoje"),
        (b"outra coisa", key, "hoje"),
    ):
        with pytest.raises(ExternalServiceError):
            offsite.decrypt_stream(io.BytesIO(data), io.BytesIO(), key=used_key, name=name)


# --- Envio ---


@pytest.mark.sqlite_only
def test_nothing_readable_leaves_the_server(shop: Store, s3: FakeS3) -> None:
    _send(shop)
    outside = b"".join(s3.objects.values()) + " ".join(s3.objects).encode()
    secret = shop.settings.secret_key.get_secret_value().encode()
    for private in (PHONE.encode(), IMAGE, b"SQLite format", b"foto.jpg", b"%PDF", secret):
        assert private not in outside
    assert not [p for p in backup_service.backup_dir(shop.settings).iterdir() if not p.name.startswith("auto_")]


@pytest.mark.sqlite_only
def test_images_travel_only_once(shop: Store, s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    dump = _send(shop)
    assert len([name for name in s3.puts if name.startswith("arquivos/")]) == 2
    s3.puts.clear()
    build_object_storage(shop.settings).put_bytes("products/2/nova.jpg", b"outra foto")
    build_object_storage(shop.settings).put_bytes("products/3/repetida.jpg", IMAGE)
    second = dump.with_name("auto_20991231T030000Z.db")
    shutil.copy(dump, second)
    assert offsite.send_backup(shop.settings, second) == 4
    assert len([name for name in s3.puts if name.startswith("arquivos/")]) == 1


def test_large_backup_is_sent_in_parts(shop: Store, s3: FakeS3) -> None:
    dump = backup_service.backup_dir(shop.settings) / "auto_20270101T030000Z.dump"
    dump.parent.mkdir(parents=True, exist_ok=True)
    content = os.urandom(9 * 1024 * 1024)
    dump.write_bytes(content)
    offsite.send_backup(shop.settings, dump)
    folder = offsite.download_backup(shop.settings)
    assert (folder / "banco.dump").read_bytes() == content


@pytest.mark.sqlite_only
def test_old_copies_are_deleted_and_a_locked_bucket_is_fine(shop: Store, s3: FakeS3, monkeypatch) -> None:
    monkeypatch.setattr(shop.settings, "offsite_backup_keep", 2)
    dump = _send(shop)
    s3.can_delete = False
    for day in (1, 2, 3):
        newer = dump.with_name(f"auto_2099010{day}T030000Z.db")
        shutil.copy(dump, newer)
        offsite.send_backup(shop.settings, newer)
    copies = offsite.OffsiteStore(shop.settings).copies
    assert len(copies()) == 4  # nao pode apagar, mas a copia nova saiu
    s3.can_delete = True
    offsite.send_backup(shop.settings, newer)
    assert copies() == ["auto_20990103T030000Z", "auto_20990102T030000Z"]


def test_images_kept_in_a_bucket_are_all_listed(s3: FakeS3) -> None:
    s3.objects = {f"products/{number}/foto.jpg": b"x" for number in range(5)} | {"products/": b""}
    client = s3.client("s3", endpoint_url=s3.url, region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="b")
    assert len(list(S3ObjectStorage(bucket=s3.bucket, client=client).iter_keys())) == 5


# --- Rotina diaria e avisos ---


@pytest.mark.sqlite_only
def test_routine_sends_once_and_retries_every_hour(shop: Store, s3: FakeS3, monkeypatch) -> None:
    clock = datetime(2027, 1, 5, 4, 10)
    monkeypatch.setattr(offsite, "now_brasilia", lambda: clock)
    backup_service.create_backup(shop.settings)

    def turn() -> bool:
        with shop.db() as db:
            thread = offsite.send_newest_in_background(db, shop.settings)
        if thread:
            thread.join(30)
        return thread is not None

    s3.refuse = "InvalidAccessKeyId"
    assert turn() and not turn()
    state = _state(shop)
    assert state["status"] == "failed" and "recusou as chaves" in str(state["message"])
    s3.refuse = None
    clock = clock + timedelta(hours=1)
    assert turn()
    assert (_state(shop)["status"], _state(shop)["files"], _state(shop)["message"]) == ("ok", 2, None)
    clock = clock + timedelta(hours=1)
    assert not turn()


def test_maintenance_runs_the_offsite_copy(shop: Store, monkeypatch) -> None:
    called: list[str] = []
    monkeypatch.setattr("app.services.store_maintenance.send_newest_in_background", lambda *_: called.append("envio"))
    monkeypatch.setattr("app.services.store_maintenance.warn_owner_if_late", lambda *_a, **_k: called.append("aviso"))
    with shop.db() as db:
        run_store_maintenance(db, shop.settings)
    assert called == ["envio", "aviso"]


def test_owner_is_warned_once_a_day_when_copies_stop(shop: Store, monkeypatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(offsite, "notify_owner", lambda *_a, body, **_k: sent.append(body))
    clock = datetime(2027, 1, 5, 10)
    monkeypatch.setattr(offsite, "now_brasilia", lambda: clock)

    def after(age: timedelta, error: str | None = None) -> bool:
        with shop.db() as db:
            when = (datetime.now(timezone.utc) - age).isoformat()
            set_panel_setting(db, offsite.STATE_KEY, {"name": "x", "sent_at": when, "error": error})
            db.commit()
            return offsite.warn_owner_if_late(db, shop.settings)

    assert not after(timedelta(hours=20))
    assert not after(timedelta(hours=30), "Falhou uma vez.")  # ainda ha copia recente
    assert after(timedelta(days=3)) and not after(timedelta(days=3))
    clock = datetime(2027, 1, 6, 4)
    assert not after(timedelta(days=4))  # de madrugada nao incomoda
    clock = datetime(2027, 1, 6, 9)
    assert after(timedelta(days=4), "Sem espaço.") and "Sem espaço." in sent[-1]


def test_missing_configuration_shows_and_never_stops_the_store(shop: Store, monkeypatch) -> None:
    settings = shop.settings
    login_admin_with_2fa(shop.client)
    unlock_security(shop.client)

    def health() -> dict[str, str]:
        return shop.client.get("/api/v1/admin/store/system-health").json()["offsite"]

    assert health()["status"] == "waiting"
    monkeypatch.setattr(settings, "offsite_backup_key", SecretStr("curta"))
    assert health()["status"] == "incomplete" and "OFFSITE_BACKUP_KEY (valor inválido)" in health()["message"]
    assert "curta" not in health()["message"]
    monkeypatch.setattr(settings, "backup_keep_days", 0)
    assert "BACKUP_KEEP_DAYS" in health()["message"]
    for name in ("bucket", "access_key", "secret_key"):
        monkeypatch.setattr(settings, f"offsite_backup_{name}", None)
    assert health()["status"] == "off"
    with shop.db() as db:
        assert offsite.send_newest_in_background(db, settings) is None


# --- Volta ---


@pytest.mark.sqlite_only
def test_store_is_rebuilt_on_another_server(shop: Store, tmp_path: Path, monkeypatch) -> None:
    """Servidor perdido: so restam o armazenamento e a OFFSITE_BACKUP_KEY."""
    old = shop.settings
    with shop.db() as db:
        expected = db.execute(select(Order.order_number, Order.recipient_phone, Order.total_amount)).all()
    assert PHONE in expected[0][1]
    data_key = Fernet.generate_key().decode()
    monkeypatch.setattr(old, "data_encryption_keys", SecretStr(data_key))
    _send(shop)
    remote = {name: getattr(old, name) for name in Settings.model_fields if name.startswith("offsite_backup_")}
    new = Settings(
        _env_file=None, data_dir=tmp_path / "novo", documents_dir=tmp_path / "novo" / "documents",
        secret_key="outra-instalacao-com-outro-segredo-123456", database_url="sqlite://", **remote,
    )  # type: ignore[call-arg]
    folder = offsite.download_backup(new)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in folder.rglob("*") if p.is_file()} == {0o600}

    assert offsite.restore_files(new, folder) == 2
    assert build_object_storage(new).get_bytes("products/1/foto.jpg") == IMAGE
    assert (new.resolved_documents_dir / "catálogo.pdf").read_bytes() == b"%PDF tabela"

    keys = (folder / "data_encryption_keys").read_text()
    assert keys == data_key
    update = {
        "database_url": f"sqlite:///{folder / 'banco.db'}",
        "secret_key": SecretStr((folder / "secret_key").read_text()),
        "data_encryption_keys": SecretStr(keys),
    }
    raw = sqlite3.connect(folder / "banco.db")
    assert raw.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert PHONE not in str(raw.execute("SELECT recipient_phone FROM orders").fetchall())
    raw.close()
    manager = create_database_manager(new.model_copy(update=update))
    try:
        with manager.session_factory() as db:
            rows = db.execute(select(Order.order_number, Order.recipient_phone, Order.total_amount)).all()
        assert rows == expected
    finally:
        manager.dispose()


@pytest.mark.sqlite_only
def test_wrong_key_downloads_nothing(shop: Store, monkeypatch) -> None:
    _send(shop)
    monkeypatch.setattr(shop.settings, "offsite_backup_key", SecretStr(Fernet.generate_key().decode()))
    with pytest.raises(AlphatrixBaseError, match="a chave é outra"):
        offsite.download_backup(shop.settings)
    assert not list(backup_service.backup_dir(shop.settings).glob("restauracao_*"))


@pytest.mark.sqlite_only
def test_command_line_sends_lists_and_downloads(shop: Store, s3: FakeS3, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: shop.settings)
    assert cli.main(["send"]) == 0 and "enviada e conferida, com 2 arquivos" in capsys.readouterr().out
    assert cli.main(["list"]) == 0
    copy = capsys.readouterr().out.strip()
    assert cli.main(["download", copy]) == 0
    folder = capsys.readouterr().out.strip()
    assert cli.main(["restore-files", folder]) == 0
    assert _state(shop)["status"] == "ok"
    s3.refuse = "SignatureDoesNotMatch"
    assert cli.main(["list"]) == 1
    error = capsys.readouterr().err
    assert "recusou as chaves" in error and "teste-segredo" not in error
