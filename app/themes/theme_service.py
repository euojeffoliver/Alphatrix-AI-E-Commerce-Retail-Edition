"""Aplicacao de presets de tema sobre StoreSettings sem duplicar logica de negocio."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import User
from app.exceptions import ResourceNotFoundError
from app.services import store_config_service
from app.themes.presets import get_theme_preset


def apply_theme_preset(
    db: Session,
    *,
    theme_slug: str,
    actor_user: User | None = None,
    store_name: str | None = None,
    showcase_limit: int | None = None,
) -> dict[str, Any]:
    """Aplica tema visual fixo na loja preservando identidade institucional, dados e regras comerciais."""
    preset = get_theme_preset(theme_slug)
    if preset is None:
        raise ResourceNotFoundError(f"Tema '{theme_slug}' não encontrado.")

    current = store_config_service.get_store_settings_snapshot(db)
    payload: dict[str, Any] = {
        "active_theme_slug": preset["slug"],
        "theme_tokens": dict(preset["theme_tokens"]),
    }
    if not str(current.get("tagline") or "").strip():
        payload["tagline"] = preset["tagline"]
    if store_name is not None:
        payload["store_name"] = store_name
    if showcase_limit is not None:
        payload["showcase_limit"] = showcase_limit

    updated = store_config_service.update_store_settings(
        db,
        payload=payload,
        actor_user=actor_user,
    )
    return {
        **updated,
        "applied_preset": preset,
    }
