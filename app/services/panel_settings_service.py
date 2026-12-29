"""Configuracoes do painel em chave/valor, com segredo sempre cifrado."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import AppSetting, User


def get_panel_setting(db: Session, key: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """Valores salvos sobre os padroes; chave desconhecida gravada antes e ignorada."""
    row = db.get(AppSetting, key)
    saved = row.value_json if row is not None else {}
    return {name: saved.get(name, default) for name, default in defaults.items()}


def set_panel_setting(
    db: Session, key: str, values: dict[str, Any], *, actor: User | None = None
) -> AppSetting:
    """Mescla os valores. Nao faz commit."""
    row = db.get(AppSetting, key)
    if row is None:
        row = AppSetting(key=key, value_json={})
        db.add(row)
    row.value_json = {**row.value_json, **values}
    row.updated_by_user_id = actor.id if actor is not None else None
    return row
