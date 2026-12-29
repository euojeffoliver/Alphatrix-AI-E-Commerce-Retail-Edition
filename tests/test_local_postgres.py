"""Troca do endereco do banco no .env e protecao da limpeza."""

from __future__ import annotations

from pathlib import Path
import stat

import pytest

from app.config import Settings
from scripts import local_postgres, reset_clean


def test_env_keeps_everything_but_the_database(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('SECRET_KEY="abc"\nDATABASE_URL="sqlite:///data/loja.db"\n# nota\n', encoding="utf-8")
    local_postgres._point_env_to(env, r"postgresql+psycopg://loja:a\1b@127.0.0.1:5434/loja")
    assert env.read_text(encoding="utf-8").splitlines() == [
        'SECRET_KEY="abc"', r'DATABASE_URL="postgresql+psycopg://loja:a\1b@127.0.0.1:5434/loja"', "# nota",
        'AUTO_CREATE_SCHEMA="false"',
    ]
    assert stat.S_IMODE(env.stat().st_mode) == 0o600 and [item.name for item in tmp_path.iterdir()] == [".env"]


@pytest.mark.parametrize("url", ["sqlite:///data/loja.db", "postgresql+psycopg://loja:x@postgres:5432/loja"])
def test_other_databases_are_left_alone(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_postgres, "start", lambda: pytest.fail("não podia ligar"))
    assert local_postgres.start_for(url) is False


def test_cleaning_refuses_a_postgres_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    photo = tmp_path / "uploads" / "foto.png"
    photo.parent.mkdir()
    photo.touch()
    settings = Settings(
        _env_file=None, app_env="testing", database_url="postgresql+psycopg://loja:x@127.0.0.1:5434/loja",
        data_dir=tmp_path, uploads_dir=photo.parent,
    )
    monkeypatch.setattr(reset_clean, "get_settings", lambda: settings)
    with pytest.raises(SystemExit, match="Nada foi apagado"):
        reset_clean.reset_workspace_data()
    assert photo.exists()
