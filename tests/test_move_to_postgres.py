"""Passagem da loja do SQLite para o PostgreSQL. Roda quando existe TEST_POSTGRES_URL (no CI, sempre)."""

from __future__ import annotations

from datetime import timedelta
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.database.base import Base
from app.database.models import Category, Conversation, Product, ProductVersion, User
from app.database.session import DatabaseManager
from app.services.backup_service import create_backup
from app.services.mercadopago_account import as_utc
from scripts.move_to_postgres import MoveError, move
from tests.seed_fixtures import seed_database
from tests.test_simultaneous_requests import new_postgres  # noqa: F401


# O banco de origem precisa ser um arquivo SQLite
pytestmark = pytest.mark.sqlite_only


@pytest.fixture
def old_store(tmp_path: Path, test_settings: Settings) -> DatabaseManager:
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'antigo.db'}", settings=test_settings)
    manager.init_db()
    with manager.session_factory() as db:
        seed_database(db, settings=test_settings)
        product = db.scalars(sa.select(Product)).first()
        version = ProductVersion(product_id=product.id, version_number=1, state="PUBLISHED")
        db.add(version)
        db.flush()
        # Os dois lados apontam um para o outro
        product.active_version_id = version.id
        db.add(Conversation(session_id="wuzapi_5511966664444", channel="whatsapp_wuzapi", context_json={"cor": "azul"}))
        db.commit()
    return manager


def _filled(url: str) -> list[str]:
    engine = sa.create_engine(url)
    with engine.connect() as connection:
        names = [t.name for t in Base.metadata.sorted_tables if connection.scalar(sa.select(sa.exists().select_from(t)))]
    engine.dispose()
    return names


def test_store_opens_in_postgres_with_everything(
    old_store: DatabaseManager, new_postgres: str, test_settings: Settings  # noqa: F811
) -> None:
    source = Path(old_store.engine.url.database)
    moved = move(source, new_postgres, test_settings)
    new_store = DatabaseManager(new_postgres, settings=test_settings)
    with old_store.session_factory() as old, new_store.session_factory() as new:
        assert moved["products"] == old.query(Product).count() == new.query(Product).count()
        before, after = (db.scalars(sa.select(Product).where(Product.active_version_id.is_not(None))).one() for db in (old, new))
        assert (after.id, after.price, after.active_version_id) == (before.id, before.price, before.active_version_id)
        # A hora e a mesma no relogio de qualquer fuso
        assert abs(as_utc(after.created_at) - as_utc(before.created_at)) < timedelta(milliseconds=1)
        # A agenda mostra a hora como ela volta do banco: precisa ser UTC em qualquer servidor
        assert after.created_at.utcoffset() == timedelta(0)
        # A busca exata prova que a cifra chegou inteira
        talk = new.scalars(sa.select(Conversation).where(Conversation.session_id == "wuzapi_5511966664444")).one()
        assert talk.context_json == {"cor": "azul"}
        raw = new.scalar(sa.text("SELECT session_id FROM conversations"))
        assert raw.startswith("enc1:")
        # O proximo cadastro nao repete um numero que ja existe
        new.add(Category(name="Nova", slug="categoria-nova"))
        new.commit()
        assert new.query(User).count() == old.query(User).count()
    new_store.engine.dispose()


def test_a_database_in_use_is_never_touched(
    old_store: DatabaseManager, new_postgres: str, test_settings: Settings  # noqa: F811
) -> None:
    source = Path(old_store.engine.url.database)
    first = move(source, new_postgres, test_settings)
    with pytest.raises(MoveError, match="não está vazio"):
        move(source, new_postgres, test_settings)
    assert _filled(new_postgres) == [name for name, total in first.items() if total]


def test_a_failed_check_leaves_the_new_database_empty(
    old_store: DatabaseManager, new_postgres: str, test_settings: Settings, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr("scripts.move_to_postgres._link", lambda *_args: None)
    with pytest.raises(MoveError, match="products"):
        move(Path(old_store.engine.url.database), new_postgres, test_settings)
    assert _filled(new_postgres) == []


def test_only_postgres_receives_the_store(tmp_path: Path, test_settings: Settings) -> None:
    source = tmp_path / "antigo.db"
    with pytest.raises(MoveError, match="não encontrado"):
        move(source, "postgresql+psycopg://x@127.0.0.1/x", test_settings)
    source.touch()
    with pytest.raises(MoveError, match="precisa ser PostgreSQL"):
        move(source, "sqlite:///outro.db", test_settings)


@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="Precisa do pg_dump, o mesmo programa que o backup da loja usa.")
def test_daily_backup_of_postgres_can_be_restored(
    old_store: DatabaseManager, new_postgres: str, test_settings: Settings  # noqa: F811
) -> None:
    move(Path(old_store.engine.url.database), new_postgres, test_settings)
    copy = create_backup(test_settings.model_copy(update={"database_url": new_postgres}))
    engine = sa.create_engine(new_postgres)
    with engine.begin() as connection:
        before = connection.scalar(sa.select(sa.func.count(Product.id)))
        connection.execute(sa.text("DROP TABLE products CASCADE"))
    engine.dispose()
    url = sa.make_url(new_postgres)
    subprocess.run(
        ["pg_restore", "--clean", "--if-exists", "--no-owner", "-h", url.host, "-p", str(url.port or 5432),
         "-U", url.username, "-d", url.database, str(copy)],
        env={"PATH": os.environ["PATH"], "PGPASSWORD": url.password or ""}, check=True, capture_output=True,
    )
    engine = sa.create_engine(new_postgres)
    with engine.connect() as connection:
        assert connection.scalar(sa.select(sa.func.count(Product.id))) == before > 0
    engine.dispose()
