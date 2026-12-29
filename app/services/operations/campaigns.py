"""Campanhas da loja. Nascem como rascunho e nunca saem sozinhas."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import Campaign


def prepare_campaign_logic(
    db: Session,
    *,
    title: str,
    season_or_event: str,
    message_template: str,
    target_segment: str = "all_customers",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Registra campanha sazonal preparada no banco (sem disparo externo automatico)."""
    campaign = Campaign(
        title=title.strip()[:200],
        season_or_event=season_or_event.strip()[:120],
        target_segment=target_segment.strip()[:120],
        message_template=message_template.strip(),
        status="prepared",
        metadata_json={"external_dispatch_enabled": False, **(metadata or {})},
    )
    db.add(campaign)
    db.commit()
    db.refresh(campaign)

    return {
        "campaign_id": campaign.id,
        "title": campaign.title,
        "season_or_event": campaign.season_or_event,
        "target_segment": campaign.target_segment,
        "message_template": campaign.message_template,
        "status": campaign.status,
        "external_dispatch": False,
    }
