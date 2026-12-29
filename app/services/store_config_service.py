"""Servico de configuracoes da loja, horarios, limite de vitrine e tema visual."""

from __future__ import annotations

import copy
import re
import threading
import time
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.models import StoreSettings, User
from app.exceptions import DomainValidationError
from app.services.site_campaign_service import get_site_campaign
from app.services.site_chat import DEFAULTS as SITE_CHAT_DEFAULTS, site_chat_options
from app.timezone_utils import DEFAULT_OPENING_HOURS, format_opening_hours, now_brasilia

DEFAULT_BUSINESS_HOURS: dict[str, str] = {
    **DEFAULT_OPENING_HOURS,
    "delivery_windows": "08h às 18h (janelas de 2h)",
    # Prazo de entrega em dias uteis; vazio = a loja combina a data com o cliente
    "delivery_days": "",
    # Contatos da tela "Nao conseguiu entrar?"; vazio = so o texto de atendimento
    "support_phone": "",
    "support_email": "",
}

_MAX_CLOSED_DATES = 60

_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_SAFE_THEME_URL_RE = re.compile(
    r"^(?:/(?:static|storage|media)/[A-Za-z0-9._/\-]+|data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=]+)$"
)
_UNSAFE_CSS_TOKEN_RE = re.compile(r"[{};<>]|url\s*\(|expression\s*\(|@import", re.IGNORECASE)


def _sanitize_theme_token_value(key: str, raw_value: Any) -> Any:
    """Valida tokens visuais contra CSS Injection antes de gravar no banco."""
    if key == "complementary_colors" and isinstance(raw_value, list):
        safe_colors: list[str] = []
        for item in raw_value[:6]:
            c = str(item).strip()
            if c and not _HEX_COLOR_RE.match(c):
                raise DomainValidationError(
                    f"Cor complementar inválida em theme_tokens: '{c[:24]}'. Use código HEX (#RRGGBB)."
                )
            if c:
                safe_colors.append(c)
        return safe_colors

    val = str(raw_value).strip()[:300]
    if key.endswith("_color"):
        if not _HEX_COLOR_RE.match(val):
            raise DomainValidationError(
                f"Cor inválida para '{key}': informe um código hexadecimal válido (ex.: #0f1115)."
            )
        return val
    if key in {"logo_url", "favicon_url"}:
        if val and not _SAFE_THEME_URL_RE.match(val):
            raise DomainValidationError(
                f"URL inválida para '{key}': utilize apenas arquivos enviados pela plataforma."
            )
        return val
    if _UNSAFE_CSS_TOKEN_RE.search(val):
        raise DomainValidationError(
            f"Valor inválido para token visual '{key}': caracteres CSS não permitidos."
        )
    return val

DEFAULT_THEME_TOKENS: dict[str, Any] = {
    "primary_color": "#0f1115",
    "secondary_color": "#252932",
    "accent_color": "#ff4d00",
    "bg_color": "#eceff4",
    "surface_color": "#ffffff",
    "text_color": "#0f1115",
    "text_muted_color": "#556070",
    "hero_bg_color": "#8d949e",
    "hero_text_color": "#ffffff",
    "hero_title": "",
    "complementary_colors": ["#8d949e", "#252932", "#ff4d00"],
    "font_display": "'SF Pro Display', 'Inter', system-ui, -apple-system, sans-serif",
    "font_body": "'Inter', system-ui, -apple-system, sans-serif",
    "logo_mark": "AX",
    "logo_url": "",
    "favicon_url": "",
}


_INTERNAL_TOKEN_KEYS: frozenset[str] = frozenset(
    {
        "logo_proposals",
        "palette_proposals",
        "logo_storage_key",
        "favicon_storage_key",
        "gemini_image_model_override",
        "ai_image_generation_enabled",
    }
)


def _sanitize_public_theme_tokens(raw_tokens: dict[str, Any] | None, *, store_name: str) -> dict[str, Any]:
    merged = {**DEFAULT_THEME_TOKENS}
    for k, v in (raw_tokens or {}).items():
        if k in _INTERNAL_TOKEN_KEYS:
            continue
        merged[k] = v
    if not str(merged.get("logo_mark") or "").strip():
        merged["logo_mark"] = "AX" if store_name.upper() == "ALPHATRIX" else store_name[:2].upper()
    return merged


def is_ai_image_generation_enabled(db: Session | None) -> bool:
    """Geracao de imagens via IA e opcional e desligada por padrao para uso gratuito sem billing."""
    if db is not None:
        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        if row is not None and isinstance(row.theme_tokens_json, dict):
            return bool(row.theme_tokens_json.get("ai_image_generation_enabled", False))
    return False


def require_ai_images_enabled(db: Session) -> None:
    """Barreira no servidor: esconder o botao nao impede uma chamada direta, que seria cobrada."""
    if not is_ai_image_generation_enabled(db):
        raise DomainValidationError(
            "A criação de imagens com IA está desligada. Ligue em Inteligência artificial, Funções da IA."
        )


def get_effective_gemini_image_model(
    db: Session | None,
    *,
    settings: Settings | None = None,
) -> str:
    cfg = settings or get_settings()
    if db is not None:
        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        if row is not None and isinstance(row.theme_tokens_json, dict):
            override = str(row.theme_tokens_json.get("gemini_image_model_override") or "").strip()
            if override and override != "auto":
                return override
    return cfg.gemini_image_model


def save_image_preferences(
    db: Session, *, settings: Settings, actor: User, enabled: bool, google_model: str | None
) -> None:
    """Liga ou desliga a imagem por IA e guarda o modelo do Google. Nao faz commit do final."""
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is None:
        update_store_settings(db, payload={}, actor_user=actor, settings=settings)
        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        assert row is not None
    tokens = {**(row.theme_tokens_json or {}), "ai_image_generation_enabled": enabled}
    if google_model:
        tokens["gemini_image_model_override"] = google_model
    row.theme_tokens_json = tokens
    row.updated_by_user_id = actor.id


def build_default_store_snapshot(settings: Settings | None = None) -> dict[str, Any]:
    """Snapshot padrao sem gravar dados automaticos no banco zerado."""
    cfg = settings or get_settings()
    store_name = (cfg.default_store_name or "ALPHATRIX").strip() or "ALPHATRIX"
    mark = "AX" if store_name.upper() == "ALPHATRIX" else store_name[:2].upper()
    tokens = {**DEFAULT_THEME_TOKENS, "logo_mark": mark}
    return {
        "store_key": "default",
        "store_name": store_name,
        "legal_name": f"{store_name} AI Commerce",
        "tagline": "Curadoria & Ofertas",
        "address": "Av. Paulista, 1500 — Bela Vista, São Paulo - SP, CEP 01310-100",
        "support_channels": "Atendimento digital 24/7 via assistente inteligente e equipe humana em horário comercial.",
        "timezone": cfg.google_calendar_timezone or "America/Sao_Paulo",
        "business_hours": dict(DEFAULT_BUSINESS_HOURS),
        "showcase_limit": 10,
        "reservation_ttl_minutes": 30,
        "active_theme_slug": "studio-concreto",
        "logo_url": "",
        "favicon_url": "",
        "theme_tokens": tokens,
        "persisted": False,
    }


def _clean_closed_dates(raw: Any) -> list[str]:
    """Dias em que a loja nao abre, em ordem e sem os que ja passaram."""
    try:
        days = {date.fromisoformat(str(day)) for day in raw}
    except (TypeError, ValueError) as exc:
        raise DomainValidationError("Data inválida nos dias em que a loja não abre.") from exc
    today = now_brasilia().date()
    upcoming = sorted(day.isoformat() for day in days if day >= today)
    if len(upcoming) > _MAX_CLOSED_DATES:
        raise DomainValidationError(f"Marque no máximo {_MAX_CLOSED_DATES} dias em que a loja não abre.")
    return upcoming


def serialize_store_settings(row: StoreSettings) -> dict[str, Any]:
    tokens = _sanitize_public_theme_tokens(row.theme_tokens_json, store_name=row.store_name)
    hours = {**DEFAULT_BUSINESS_HOURS, **(row.business_hours_json or {})}
    return {
        "id": row.id,
        "store_key": row.store_key,
        "store_name": row.store_name,
        "legal_name": row.legal_name or row.store_name,
        "tagline": row.tagline,
        "address": row.address,
        "support_channels": row.support_channels,
        "timezone": row.timezone,
        "business_hours": hours,
        "showcase_limit": int(row.showcase_limit),
        "reservation_ttl_minutes": int(getattr(row, "reservation_ttl_minutes", 30) or 30),
        "active_theme_slug": row.active_theme_slug,
        "logo_url": str(tokens.get("logo_url") or ""),
        "favicon_url": str(tokens.get("favicon_url") or ""),
        "theme_tokens": tokens,
        "persisted": True,
    }


_STORE_SETTINGS_CACHE_TTL_SECONDS = 30.0
_STORE_SETTINGS_CACHE_LOCK = threading.RLock()
_STORE_SETTINGS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _cache_key_for_db(db: Session | None) -> str:
    if db is None:
        return "none"
    bind = db.get_bind()
    return f"{id(bind)}:{bind.url}" if bind is not None else "session"


def invalidate_store_settings_cache(db: Session | None = None) -> None:
    """Invalida o cache em memoria de StoreSettings apos qualquer escrita."""
    with _STORE_SETTINGS_CACHE_LOCK:
        if db is None:
            _STORE_SETTINGS_CACHE.clear()
        else:
            _STORE_SETTINGS_CACHE.pop(_cache_key_for_db(db), None)


def get_store_settings_snapshot(
    db: Session | None,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Configuracao da loja (cache curto, limpo a cada escrita) com a campanha no ar e as opcoes do chat."""
    if db is None:
        return {**build_default_store_snapshot(settings), "campaign": None, "site_chat": dict(SITE_CHAT_DEFAULTS)}
    ck = _cache_key_for_db(db)
    now = time.monotonic()
    with _STORE_SETTINGS_CACHE_LOCK:
        cached = _STORE_SETTINGS_CACHE.get(ck)
        if cached is not None and cached[0] > now:
            return copy.deepcopy(cached[1])

    extras = {"campaign": get_site_campaign(db), "site_chat": site_chat_options(db)}
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is None:
        return {**build_default_store_snapshot(settings), **extras}
    snap = {**serialize_store_settings(row), **extras}
    with _STORE_SETTINGS_CACHE_LOCK:
        if len(_STORE_SETTINGS_CACHE) > 256:
            _STORE_SETTINGS_CACHE.clear()
        _STORE_SETTINGS_CACHE[ck] = (now + _STORE_SETTINGS_CACHE_TTL_SECONDS, copy.deepcopy(snap))
    return snap


_TEXT_LIMITS = {
    "legal_name": 200,
    "tagline": 200,
    "address": 500,
    "support_channels": 500,
    "timezone": 64,
    "active_theme_slug": 64,
}


def _new_store_row(settings: Settings | None) -> StoreSettings:
    defaults = build_default_store_snapshot(settings)
    return StoreSettings(
        store_key="default",
        store_name=defaults["store_name"],
        legal_name=defaults["legal_name"],
        tagline=defaults["tagline"],
        address=defaults["address"],
        support_channels=defaults["support_channels"],
        timezone=defaults["timezone"],
        business_hours_json=defaults["business_hours"],
        showcase_limit=defaults["showcase_limit"],
        reservation_ttl_minutes=defaults["reservation_ttl_minutes"],
        active_theme_slug=defaults["active_theme_slug"],
        theme_tokens_json=defaults["theme_tokens"],
    )


def _apply_basic_fields(row: StoreSettings, payload: dict[str, Any]) -> None:
    """Nome, textos e limites. Campo ausente ou vazio (None) fica como estava."""
    if payload.get("store_name") is not None:
        name = str(payload["store_name"]).strip()
        if len(name) < 2:
            raise DomainValidationError("Nome da loja deve ter ao menos 2 caracteres.")
        row.store_name = name[:120]
    for field, max_length in _TEXT_LIMITS.items():
        if payload.get(field) is not None:
            setattr(row, field, str(payload[field]).strip()[:max_length])
    if payload.get("showcase_limit") is not None:
        limit = int(payload["showcase_limit"])
        if not 1 <= limit <= 100:
            raise DomainValidationError("showcase_limit deve estar entre 1 e 100.")
        row.showcase_limit = limit
    if payload.get("reservation_ttl_minutes") is not None:
        minutes = int(payload["reservation_ttl_minutes"])
        if not 1 <= minutes <= 1440:
            raise DomainValidationError("reservation_ttl_minutes deve estar entre 1 e 1440 minutos.")
        row.reservation_ttl_minutes = minutes


def _clean_hours_value(key: str, raw: Any) -> str:
    """Confere um campo de funcionamento ou contato e devolve no formato gravado."""
    value = str(raw).strip()[:120]
    if key in DEFAULT_OPENING_HOURS:
        try:
            return format_opening_hours(value)
        except ValueError as exc:
            raise DomainValidationError(
                "Horário de funcionamento inválido: a abertura deve ser antes do fechamento (ex.: 09h às 19h)."
            ) from exc
    if not value:
        return value
    if key == "delivery_days":
        if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 90):
            raise DomainValidationError("Prazo de entrega deve ser de 1 a 90 dias úteis.")
        return str(int(value))
    if key == "support_phone" and len(re.sub(r"\D", "", value)) not in range(8, 14):
        raise DomainValidationError("Telefone de suporte inválido. Use DDD e número.")
    if key == "support_email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise DomainValidationError("E-mail de suporte inválido.")
    return value


def _merge_business_hours(row: StoreSettings, changes: dict[str, Any]) -> dict[str, Any]:
    merged = {**DEFAULT_BUSINESS_HOURS, **(row.business_hours_json or {})}
    for key, raw in changes.items():
        if raw is None:
            continue
        if key == "closed_dates":
            merged[key] = _clean_closed_dates(raw)
        else:
            merged[str(key)[:40]] = _clean_hours_value(key, raw)
    return merged


def _merge_theme_tokens(row: StoreSettings, changes: dict[str, Any]) -> dict[str, Any]:
    merged = {**DEFAULT_THEME_TOKENS, **(row.theme_tokens_json or {})}
    for key, raw in changes.items():
        if raw is None or key in _INTERNAL_TOKEN_KEYS:
            continue
        clean_key = str(key)[:48]
        merged[clean_key] = _sanitize_theme_token_value(clean_key, raw)
    return merged


def update_store_settings(
    db: Session,
    *,
    payload: dict[str, Any],
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Cria ou atualiza StoreSettings com validacao de limites e trilha de auditoria."""
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is not None:
        before = serialize_store_settings(row)
    else:
        before = build_default_store_snapshot(settings)
        row = _new_store_row(settings)
        db.add(row)

    _apply_basic_fields(row, payload)
    if isinstance(payload.get("business_hours"), dict):
        row.business_hours_json = _merge_business_hours(row, payload["business_hours"])
    if isinstance(payload.get("theme_tokens"), dict):
        row.theme_tokens_json = _merge_theme_tokens(row, payload["theme_tokens"])
    if actor_user is not None:
        row.updated_by_user_id = actor_user.id

    db.flush()
    record_audit_log(
        db,
        action="store_settings.updated",
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=actor_user,
        before_data=before,
        after_data=serialize_store_settings(row),
        request_id=request_id,
    )
    db.commit()
    db.refresh(row)
    invalidate_store_settings_cache(db)
    return serialize_store_settings(row)
