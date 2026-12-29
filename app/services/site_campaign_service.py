"""Campanha no ar no site: faixa, banner, selo e cores, por cima de qualquer tema da loja."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import AppSetting, Campaign, User
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.timezone_utils import now_brasilia

# So uma campanha fica no ar por vez: a chave guarda qual
SETTING_KEY = "site_campaign"
SITE_COLORS = "site"
MAX_DISCOUNT_PERCENT = 90
# Desconto e temporario: um prazo maior que este costuma ser data digitada errada
MAX_OFFER_DAYS = 90
_PERCENT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:%|por\s*cento)", re.IGNORECASE)


def _palette(label: str, background: str, accent: str, hover: str, contrast: str = "#ffffff") -> dict[str, str]:
    return {"label": label, "background": background, "accent": accent, "hover": hover, "contrast": contrast}


PALETTES: dict[str, dict[str, str]] = {
    "natal": _palette("Natal", "#7a1020", "#c8102e", "#a30d25"),
    "ano_novo": _palette("Ano-Novo", "#14213d", "#f2c14e", "#e0ab2b", "#111111"),
    "black_friday": _palette("Black Friday", "#0b0b0c", "#ffcc00", "#e6b800", "#111111"),
    "maes": _palette("Dia das Mães", "#8a2252", "#c2185b", "#9c1349"),
    "pais": _palette("Dia dos Pais", "#12355b", "#1d5fa8", "#174c87"),
    "criancas": _palette("Dia das Crianças", "#5b2a86", "#7b3fb5", "#64319a"),
    "verao": _palette("Verão", "#0f5c63", "#c8410b", "#a83608"),
}


def palette_options() -> list[dict[str, str]]:
    return [{"id": SITE_COLORS, "label": "Cores do site"}, *({"id": k, **v} for k, v in PALETTES.items())]


def active_campaign_id(db: Session) -> int:
    return int(get_panel_setting(db, SETTING_KEY, {"campaign_id": 0})["campaign_id"] or 0)


def set_active_campaign(db: Session, campaign_id: int, *, actor: User) -> None:
    """Zero tira a campanha do ar. Nao faz commit."""
    set_panel_setting(db, SETTING_KEY, {"campaign_id": campaign_id}, actor=actor)


def site_options(campaign: Campaign) -> dict[str, Any]:
    """O que a loja escolheu para o site, ou uma sugestao tirada do proprio texto."""
    saved = (campaign.metadata_json or {}).get("site") or {}
    season = campaign.season_or_event
    suggested = next((k for k, p in PALETTES.items() if p["label"].lower() in season.lower()), SITE_COLORS)
    percent = saved.get("discount_percent")
    badge = f"{percent}% OFF" if percent else season if len(season) <= 18 else ""
    return {
        "headline": saved.get("headline") or campaign.title[:90],
        "badge": saved.get("badge", badge),
        "palette": saved.get("palette") if saved.get("palette") in {SITE_COLORS, *PALETTES} else suggested,
        "ends_on": saved.get("ends_on"),
        "discount_percent": percent,
        # Vazio: a mesma pessoa pode comprar com desconto quantas vezes quiser
        "uses_per_customer": saved.get("uses_per_customer", 1),
    }


@dataclass(frozen=True)
class CampaignOffer:
    """Desconto da campanha que esta no ar agora."""

    campaign_id: int
    title: str
    percent: int
    ends_on: date
    uses_per_customer: int | None

    @property
    def ends_at(self) -> datetime:
        """Fim do ultimo dia, no horario de Brasilia."""
        return now_brasilia().replace(
            year=self.ends_on.year, month=self.ends_on.month, day=self.ends_on.day,
            hour=23, minute=59, second=59, microsecond=0,
        )


def live_offer(db: Session) -> CampaignOffer | None:
    """Le sempre do banco, nunca do cache: tirar a campanha do ar corta o desconto na mesma hora."""
    fresh = {"populate_existing": True}
    row = db.scalar(select(AppSetting).where(AppSetting.key == SETTING_KEY), execution_options=fresh)
    campaign_id = int((row.value_json if row else {}).get("campaign_id") or 0)
    campaign = (
        db.scalar(select(Campaign).where(Campaign.id == campaign_id), execution_options=fresh) if campaign_id else None
    )
    if campaign is None or campaign.status == "cancelled":
        return None
    options = site_options(campaign)
    if not options["discount_percent"] or not options["ends_on"] or is_expired(options):
        return None
    return CampaignOffer(
        campaign_id=campaign.id,
        title=campaign.title,
        percent=int(options["discount_percent"]),
        ends_on=date.fromisoformat(options["ends_on"]),
        uses_per_customer=options["uses_per_customer"],
    )


def check_offer(options: dict[str, Any]) -> str | None:
    """Motivo para recusar o desconto escolhido, ou None."""
    if not options.get("discount_percent"):
        return None
    if not options.get("ends_on"):
        return "Escolha o último dia da campanha. É até ele que o cupom vale."
    if date.fromisoformat(options["ends_on"]) > now_brasilia().date() + timedelta(days=MAX_OFFER_DAYS):
        return f"Uma campanha com desconto pode durar até {MAX_OFFER_DAYS} dias. Escolha uma data mais próxima."
    return None


def percents(text: str) -> set[float]:
    """Porcentagens escritas em um texto: '10%', '10 % OFF' e '10 por cento'."""
    return {float(raw.replace(",", ".")) for raw in _PERCENT_RE.findall(text)}


def offer_warnings(texts: list[str], percent: int | None) -> list[str]:
    """Anunciar um desconto que o carrinho nao da e propaganda enganosa: o painel avisa antes."""
    # Acima do teto nao e desconto: "100% algodao"
    promised = {value for value in percents(" ".join(texts)) if value <= MAX_DISCOUNT_PERCENT}
    wrong = sorted(promised - {float(percent or 0)})
    real = f"o cupom é de {percent}%" if percent else "a campanha está sem cupom"
    return [f"O texto fala em {value:g}%, mas {real}." for value in wrong]


def is_expired(options: dict[str, Any]) -> bool:
    ends_on = options.get("ends_on")
    return bool(ends_on) and date.fromisoformat(ends_on) < now_brasilia().date()


def get_site_campaign(db: Session) -> dict[str, Any] | None:
    """Campanha que a loja deve mostrar agora. None quando nao ha ou ja passou do prazo."""
    campaign_id = active_campaign_id(db)
    campaign = db.get(Campaign, campaign_id) if campaign_id else None
    if campaign is None or campaign.status == "cancelled":
        return None
    options = site_options(campaign)
    if is_expired(options):
        return None
    colors = PALETTES.get(options["palette"])
    tokens = (
        {
            "accent_color": colors["accent"],
            "accent_end_color": colors["accent"],
            "accent_hover_color": colors["hover"],
            "accent_contrast_color": colors["contrast"],
            "hero_bg_color": colors["background"],
            "hero_text_color": "#ffffff",
        }
        if colors
        else {}
    )
    return {
        "title": campaign.title,
        "text": campaign.message_template,
        "headline": options["headline"],
        "badge": options["badge"],
        "background": colors["background"] if colors else None,
        "tokens": tokens,
        "offer": _offer_label(options),
    }


def _offer_label(options: dict[str, Any]) -> dict[str, Any] | None:
    """O que a loja mostra sobre o desconto, com a regra inteira a vista."""
    if not options["discount_percent"] or not options["ends_on"]:
        return None
    ends_on = date.fromisoformat(options["ends_on"])
    limit = options["uses_per_customer"]
    rule = "" if limit is None else ", 1 compra por cliente" if limit == 1 else f", {limit} compras por cliente"
    return {
        "percent": int(options["discount_percent"]),
        "text": f"{options['discount_percent']}% de desconto em todos os produtos até {ends_on:%d/%m}{rule}."
        " O cupom entra no carrinho de quem tem conta.",
    }
