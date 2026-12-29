"""Servico de configuracao institucional, logotipo e temas fixos do modulo Website."""

from __future__ import annotations

import re
import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.ai.image_generation import ImageGeneratorProvider, build_image_generator_provider
from app.core.audit import record_audit_log
from app.core.storage.base import ObjectStorage
from app.database.base import utc_now
from app.database.models import StoreSettings, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.multimodal.capabilities import (
    sanitize_media_filename,
    validate_favicon_upload,
    validate_image_upload,
)
from app.services import store_config_service
from app.services.public_address_service import describe_public_address, save_public_address
from app.themes.presets import list_theme_presets

_MAX_PROPOSALS = 8


def _ext_for_mime(mime_type: str) -> str:
    lower = (mime_type or "").lower()
    if "jpeg" in lower or "jpg" in lower:
        return ".jpg"
    if "webp" in lower:
        return ".webp"
    return ".png"


_ADDRESS_CEP_RE = re.compile(r"[\s,;–—-]*\bCEP:?\s*(\d{5})-?(\d{3})\b", re.IGNORECASE)


def split_address_cep(address: str) -> tuple[str, str]:
    """Separa o CEP do endereco para o formulario; no banco os dois ficam no mesmo texto."""
    match = _ADDRESS_CEP_RE.search(address or "")
    if not match:
        return (address or "").strip(), ""
    return _ADDRESS_CEP_RE.sub("", address).strip(), f"{match.group(1)}-{match.group(2)}"


def _join_address_cep(address: str, postal_code: str) -> str:
    digits = re.sub(r"\D", "", postal_code)
    if postal_code.strip() and len(digits) != 8:
        raise DomainValidationError("CEP inválido: informe os 8 números (ex.: 01310-100).")
    street, _ = split_address_cep(address)
    if not digits:
        return street
    cep = f"CEP {digits[:5]}-{digits[5:]}"
    return f"{street}, {cep}" if street else cep


def _ensure_store_row(db: Session, settings: Settings) -> StoreSettings:
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is not None:
        return row
    defaults = store_config_service.build_default_store_snapshot(settings)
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
        active_theme_slug=defaults["active_theme_slug"],
        theme_tokens_json=dict(defaults["theme_tokens"]),
    )
    db.add(row)
    db.flush()
    return row


def get_branding_workspace_state(
    db: Session,
    *,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Retorna configuracao ativa, propostas de logo e lista de temas fixos disponiveis."""
    cfg = settings or get_settings()
    snap = store_config_service.get_store_settings_snapshot(db, settings=cfg)
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    raw_tokens = dict(row.theme_tokens_json or {}) if row is not None else {}
    address_line, postal_code = split_address_cep(snap["address"])
    return {
        **snap,
        "address_line": address_line,
        "postal_code": postal_code,
        "public_address": describe_public_address(db, cfg),
        "logo_proposals": list(raw_tokens.get("logo_proposals") or []),
        "available_themes": list_theme_presets(),
    }


def update_institutional_identity(
    db: Session,
    *,
    store_name: str,
    tagline: str,
    legal_name: str | None = None,
    address: str | None = None,
    support_channels: str | None = None,
    hero_title: str | None = None,
    postal_code: str | None = None,
    business_hours: dict[str, Any] | None = None,
    public_address: str | None = None,
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Troca o nome, a frase e os textos sobre a loja."""
    cfg = settings or get_settings()
    clean_name = store_name.strip()
    clean_tagline = tagline.strip()
    if len(clean_name) < 2:
        raise DomainValidationError("Nome principal da empresa precisa ter ao menos 2 caracteres.")
    if len(clean_tagline) < 2:
        raise DomainValidationError("Slogan precisa ter ao menos 2 caracteres.")

    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    cur_mark = str((row.theme_tokens_json or {}).get("logo_mark") or "") if row else ""
    next_mark = "AX" if clean_name.upper() == "ALPHATRIX" else clean_name[:2].upper()
    if cur_mark and len(cur_mark) <= 3 and cur_mark != "AX":
        next_mark = clean_name[:2].upper()

    theme_patch: dict[str, Any] = {"logo_mark": next_mark}
    if hero_title is not None:
        theme_patch["hero_title"] = hero_title.strip()[:120]

    payload: dict[str, Any] = {
        "store_name": clean_name,
        "tagline": clean_tagline,
        "theme_tokens": theme_patch,
    }
    if legal_name is not None:
        payload["legal_name"] = legal_name.strip() or f"{clean_name} Commerce"
    if postal_code is not None:
        current = store_config_service.get_store_settings_snapshot(db, settings=cfg)["address"]
        payload["address"] = _join_address_cep(current if address is None else address, postal_code)
    elif address is not None:
        payload["address"] = address.strip()
    if business_hours is not None:
        payload["business_hours"] = business_hours
    if support_channels is not None:
        payload["support_channels"] = support_channels.strip()

    if public_address is not None:
        save_public_address(db, cfg, raw=public_address, actor=actor_user, request_id=request_id)
    store_config_service.update_store_settings(
        db,
        payload=payload,
        actor_user=actor_user,
        settings=cfg,
        request_id=request_id,
    )
    return get_branding_workspace_state(db, settings=cfg)


def stage_manual_logo_proposal(
    db: Session,
    *,
    filename: str,
    content: bytes,
    storage: ObjectStorage,
    actor_user: User | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Guarda o logo enviado como previa, para ver antes de aplicar."""
    cfg = settings or get_settings()
    mime_type = validate_image_upload(
        filename=filename,
        content=content,
        max_size_bytes=cfg.max_upload_size_bytes,
    )
    ext = _ext_for_mime(mime_type)
    safe_name = sanitize_media_filename(filename or f"logo{ext}", ext)
    proposal_id = f"logo-{secrets.token_hex(6)}"
    storage_key = f"website/logos/{proposal_id}_{safe_name}"
    stored = storage.put_bytes(storage_key, content, content_type=mime_type)

    try:
        row = _ensure_store_row(db, cfg)
        raw_tokens = dict(row.theme_tokens_json or {})
        proposals = list(raw_tokens.get("logo_proposals") or [])
        proposal = {
            "proposal_id": proposal_id,
            "source": "manual_upload",
            "status": "PENDING",
            "preview_url": stored.url,
            "storage_key": stored.key,
            "mime_type": mime_type,
            "prompt_description": safe_name,
            "style_hint": "manual",
            "created_at": utc_now().isoformat(),
        }
        proposals.insert(0, proposal)
        raw_tokens["logo_proposals"] = proposals[:_MAX_PROPOSALS]
        row.theme_tokens_json = raw_tokens
        if actor_user is not None:
            row.updated_by_user_id = actor_user.id

        record_audit_log(
            db,
            action="website.logo_staged",
            entity_type="store_settings",
            entity_id=row.id,
            actor_user=actor_user,
            after_data={"proposal_id": proposal_id, "source": "manual_upload", "url": stored.url},
        )
        db.commit()
        store_config_service.invalidate_store_settings_cache(db)
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.key)
        except Exception:
            pass
        raise
    return proposal


def generate_ai_logo_proposal(
    db: Session,
    *,
    prompt_description: str,
    style_hint: str = "minimal_modern",
    reference_filename: str | None = None,
    reference_image_bytes: bytes | None = None,
    storage: ObjectStorage,
    image_provider: ImageGeneratorProvider | None = None,
    actor_user: User | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Cria uma opcao de logo com a IA. Ela fica em previa: so entra no site quando alguem aprova."""
    store_config_service.require_ai_images_enabled(db)
    cfg = settings or get_settings()
    snap = store_config_service.get_store_settings_snapshot(db, settings=cfg)
    tokens = snap.get("theme_tokens") or {}

    ref_mime: str | None = None
    if reference_image_bytes:
        ref_mime = validate_image_upload(
            filename=reference_filename or "ref.png",
            content=reference_image_bytes,
            max_size_bytes=cfg.max_upload_size_bytes,
        )

    preferred_img_model = store_config_service.get_effective_gemini_image_model(db, settings=cfg)
    provider = image_provider or build_image_generator_provider(
        cfg,
        preferred_model=preferred_img_model,
    )
    gen = provider.generate_brand_logo(  # type: ignore[attr-defined]
        brand_name=snap["store_name"],
        tagline=snap.get("tagline"),
        prompt_description=prompt_description,
        style_hint=style_hint,
        colors_hint=[
            str(tokens.get("primary_color") or "#0f1115"),
            str(tokens.get("accent_color") or "#ff4d00"),
        ],
        reference_image_bytes=reference_image_bytes,
        reference_mime_type=ref_mime,
    )

    out_ext = _ext_for_mime(gen.mime_type)
    safe_name = sanitize_media_filename(f"logo-ia{out_ext}", out_ext)
    out_mime = validate_image_upload(
        filename=safe_name,
        content=gen.image_bytes,
        max_size_bytes=cfg.max_upload_size_bytes,
    )
    proposal_id = f"logo-{secrets.token_hex(6)}"
    storage_key = f"website/logo_proposals/{proposal_id}_{safe_name}"
    stored = storage.put_bytes(storage_key, gen.image_bytes, content_type=out_mime)

    try:
        row = _ensure_store_row(db, cfg)
        raw_tokens = dict(row.theme_tokens_json or {})
        proposals = list(raw_tokens.get("logo_proposals") or [])
        proposal = {
            "proposal_id": proposal_id,
            "source": "nano_banana_ai",
            "status": "PENDING",
            "preview_url": stored.url,
            "storage_key": stored.key,
            "mime_type": out_mime,
            "prompt_description": prompt_description.strip()[:500],
            "style_hint": style_hint,
            "model_name": gen.model_name,
            "created_at": utc_now().isoformat(),
        }
        proposals.insert(0, proposal)
        raw_tokens["logo_proposals"] = proposals[:_MAX_PROPOSALS]
        row.theme_tokens_json = raw_tokens
        if actor_user is not None:
            row.updated_by_user_id = actor_user.id

        record_audit_log(
            db,
            action="website.logo_ai_generated",
            entity_type="store_settings",
            entity_id=row.id,
            actor_user=actor_user,
            after_data={"proposal_id": proposal_id, "model": gen.model_name, "url": stored.url},
        )
        db.commit()
        store_config_service.invalidate_store_settings_cache(db)
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.key)
        except Exception:
            pass
        raise
    return proposal


def decide_logo_proposal(
    db: Session,
    *,
    proposal_id: str,
    approve: bool,
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Aprova (aplicando globalmente) ou rejeita proposta de logotipo."""
    cfg = settings or get_settings()
    row = _ensure_store_row(db, cfg)
    raw_tokens = dict(row.theme_tokens_json or {})
    proposals = list(raw_tokens.get("logo_proposals") or [])

    target: dict[str, Any] | None = None
    for item in proposals:
        if item.get("proposal_id") == proposal_id:
            target = item
            break
    if target is None:
        raise ResourceNotFoundError(f"Proposta de logotipo '{proposal_id}' não encontrada.")

    if approve:
        for item in proposals:
            if item.get("proposal_id") == proposal_id:
                item["status"] = "APPROVED"
            elif item.get("status") == "APPROVED":
                item["status"] = "ARCHIVED"
        raw_tokens["logo_url"] = target["preview_url"]
        raw_tokens["logo_storage_key"] = target.get("storage_key", "")
        action_name = "website.logo_approved"
    else:
        target["status"] = "REJECTED"
        action_name = "website.logo_rejected"

    raw_tokens["logo_proposals"] = proposals
    row.theme_tokens_json = raw_tokens
    if actor_user is not None:
        row.updated_by_user_id = actor_user.id

    record_audit_log(
        db,
        action=action_name,
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=actor_user,
        after_data={"proposal_id": proposal_id, "logo_url": raw_tokens.get("logo_url", "")},
        request_id=request_id,
    )
    db.commit()
    store_config_service.invalidate_store_settings_cache(db)
    return get_branding_workspace_state(db, settings=cfg)


def clear_active_logo(
    db: Session,
    *,
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Remove logotipo em imagem voltando ao monograma tipografico."""
    cfg = settings or get_settings()
    row = _ensure_store_row(db, cfg)
    raw_tokens = dict(row.theme_tokens_json or {})
    raw_tokens["logo_url"] = ""
    raw_tokens["logo_storage_key"] = ""
    row.theme_tokens_json = raw_tokens
    if actor_user is not None:
        row.updated_by_user_id = actor_user.id

    record_audit_log(
        db,
        action="website.logo_cleared",
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=actor_user,
        request_id=request_id,
    )
    db.commit()
    store_config_service.invalidate_store_settings_cache(db)
    return get_branding_workspace_state(db, settings=cfg)


def upload_active_favicon(
    db: Session,
    *,
    filename: str,
    content: bytes,
    storage: ObjectStorage,
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Confere e troca o icone da aba do navegador."""
    cfg = settings or get_settings()
    mime_type = validate_favicon_upload(
        filename=filename,
        content=content,
        max_size_bytes=cfg.max_upload_size_bytes,
    )
    ext_map = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/x-icon": ".ico",
        "image/svg+xml": ".svg",
    }
    ext = ext_map.get(mime_type, ".png")
    safe_name = sanitize_media_filename(filename or f"favicon{ext}", ext)
    favicon_id = f"fav-{secrets.token_hex(6)}"
    storage_key = f"website/favicons/{favicon_id}_{safe_name}"
    stored = storage.put_bytes(storage_key, content, content_type=mime_type)

    try:
        row = _ensure_store_row(db, cfg)
        raw_tokens = dict(row.theme_tokens_json or {})
        raw_tokens["favicon_url"] = stored.url
        raw_tokens["favicon_storage_key"] = stored.key
        row.theme_tokens_json = raw_tokens
        if actor_user is not None:
            row.updated_by_user_id = actor_user.id

        record_audit_log(
            db,
            action="website.favicon_updated",
            entity_type="store_settings",
            entity_id=row.id,
            actor_user=actor_user,
            after_data={"favicon_url": stored.url, "mime_type": mime_type},
            request_id=request_id,
        )
        db.commit()
        store_config_service.invalidate_store_settings_cache(db)
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.key)
        except Exception:
            pass
        raise
    return get_branding_workspace_state(db, settings=cfg)


def clear_active_favicon(
    db: Session,
    *,
    actor_user: User | None = None,
    settings: Settings | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Restaura icone da aba do navegador para o logotipo/padrao do sistema."""
    cfg = settings or get_settings()
    row = _ensure_store_row(db, cfg)
    raw_tokens = dict(row.theme_tokens_json or {})
    raw_tokens["favicon_url"] = ""
    raw_tokens["favicon_storage_key"] = ""
    row.theme_tokens_json = raw_tokens
    if actor_user is not None:
        row.updated_by_user_id = actor_user.id

    record_audit_log(
        db,
        action="website.favicon_cleared",
        entity_type="store_settings",
        entity_id=row.id,
        actor_user=actor_user,
        request_id=request_id,
    )
    db.commit()
    store_config_service.invalidate_store_settings_cache(db)
    return get_branding_workspace_state(db, settings=cfg)
