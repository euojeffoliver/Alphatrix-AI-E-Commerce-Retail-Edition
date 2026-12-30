"""O .env do Docker sai com senhas proprias e nunca apaga o que ja existe."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import create_docker_env


def test_it_fills_every_password_and_never_overwrites(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    example = (create_docker_env.BASE_DIR / ".env.example").read_text(encoding="utf-8")
    (tmp_path / ".env.example").write_text(example, encoding="utf-8")
    monkeypatch.setattr(create_docker_env, "BASE_DIR", tmp_path)

    create_docker_env.main()
    first = (tmp_path / ".env").read_text(encoding="utf-8")
    values = dict(line.split("=", 1) for line in first.splitlines() if "=" in line and not line.startswith("#"))
    assert len(values["WUZAPI_GLOBAL_ENCRYPTION_KEY"].strip('"')) == 32
    for name in ("SECRET_KEY", "POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD", "WUZAPI_ADMIN_TOKEN"):
        assert values[name].strip('"').isalnum() and "change" not in values[name]

    with pytest.raises(SystemExit, match="ja existe"):
        create_docker_env.main()
    assert (tmp_path / ".env").read_text(encoding="utf-8") == first
