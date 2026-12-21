"""Servico de configuracoes da loja, horarios, limite de vitrine e tema visual."""

from __future__ import annotations

import copy
import re
import threading
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.models import StoreSettings, User
from app.exceptions import DomainValidationError

DEFAULT_BUSINESS_HOURS: dict[str, str] = {
    "mon_fri": "09h às 19h",
    "saturday": "09h às 14h",
    "sunday": "Fechado",
    "delivery_windows": "08h às 18h (janelas de 2h)",
}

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


def get_effective_gemini_image_model(
    db: Session | None,
    *,
    settings: Settings | None = None,
) -> str:
    """Retorna modelo de imagem Nano Banana configurado no painel ou fallback do .env."""
    cfg = settings or get_settings()
    if db is not None:
        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        if row is not None and isinstance(row.theme_tokens_json, dict):
            override = str(row.theme_tokens_json.get("gemini_image_model_override") or "").strip()
            if override and override != "auto":
                return override
    return cfg.gemini_image_model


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
        "reservation_ttl_minutes": 5,
        "active_theme_slug": "studio-concreto",
        "logo_url": "",
        "favicon_url": "",
        "theme_tokens": tokens,
        "persisted": False,
    }


def serialize_store_settings(row: StoreSettings) -> dict[str, Any]:
    """Serializa registro persistido de StoreSettings preenchendo defaults faltantes."""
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
        "reservation_ttl_minutes": int(getattr(row, "reservation_ttl_minutes", 5) or 5),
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
    """Lê configuracao persistida no banco (com cache curto invalidado por escrita) ou defaults."""
    if db is not None:
        ck = _cache_key_for_db(db)
        now = time.monotonic()
        with _STORE_SETTINGS_CACHE_LOCK:
            cached = _STORE_SETTINGS_CACHE.get(ck)
            if cached is not None and cached[0] > now:
                return copy.deepcopy(cached[1])

        row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
        if row is not None:
            snap = serialize_store_settings(row)
            with _STORE_SETTINGS_CACHE_LOCK:
                if len(_STORE_SETTINGS_CACHE) > 256:
                    _STORE_SETTINGS_CACHE.clear()
                _STORE_SETTINGS_CACHE[ck] = (
                    now + _STORE_SETTINGS_CACHE_TTL_SECONDS,
                    copy.deepcopy(snap),
                )
            return snap
    return build_default_store_snapshot(settings)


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
    before = serialize_store_settings(row) if row is not None else build_default_store_snapshot(settings)

    if row is None:
        defaults = build_default_store_snapshot(settings)
        row = StoreSettings(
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
        db.add(row)

    if "store_name" in payload and payload["store_name"] is not None:
        cleaned = str(payload["store_name"]).strip()
        if len(cleaned) < 2:
            raise DomainValidationError("Nome da loja deve ter ao menos 2 caracteres.")
        row.store_name = cleaned[:120]

    for str_field, max_len in (
        ("legal_name", 200),
        ("tagline", 200),
        ("address", 500),
        ("support_channels", 500),
        ("timezone", 64),
        ("active_theme_slug", 64),
    ):
        if str_field in payload and payload[str_field] is not None:
            setattr(row, str_field, str(payload[str_field]).strip()[:max_len])

    if "showcase_limit" in payload and payload["showcase_limit"] is not None:
        limit = int(payload["showcase_limit"])
        if limit < 1 or limit > 100:
            raise DomainValidationError("showcase_limit deve estar entre 1 e 100.")
        row.showcase_limit = limit

    if "reservation_ttl_minutes" in payload and payload["reservation_ttl_minutes"] is not None:
        ttl_mins = int(payload["reservation_ttl_minutes"])
        if ttl_mins < 1 or ttl_mins > 1440:
            raise DomainValidationError("reservation_ttl_minutes deve estar entre 1 e 1440 minutos.")
        row.reservation_ttl_minutes = ttl_mins

    if "business_hours" in payload and isinstance(payload["business_hours"], dict):
        merged_hours = {**DEFAULT_BUSINESS_HOURS, **(row.business_hours_json or {})}
        for k, v in payload["business_hours"].items():
            if v is not None:
                merged_hours[str(k)[:40]] = str(v).strip()[:120]
        row.business_hours_json = merged_hours

    if "theme_tokens" in payload and isinstance(payload["theme_tokens"], dict):
        merged_tokens = {**DEFAULT_THEME_TOKENS, **(row.theme_tokens_json or {})}
        for k, v in payload["theme_tokens"].items():
            if k in _INTERNAL_TOKEN_KEYS:
                continue
            if v is None:
                continue
            clean_key = str(k)[:48]
            merged_tokens[clean_key] = _sanitize_theme_token_value(clean_key, v)
        row.theme_tokens_json = merged_tokens

    if actor_user is not None:
        row.updated_by_user_id = actor_user.id

    db.flush()
    after = serialize_store_settings(row)
    record_audit_log(
        db,
        action="store_settings.updated",
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=actor_user,
        before_data=before,
        after_data=after,
        request_id=request_id,
    )
    db.commit()
    db.refresh(row)
    invalidate_store_settings_cache(db)
    return serialize_store_settings(row)
