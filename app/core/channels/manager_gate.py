"""Gate de autenticacao e RBAC para gestores autorizados em canais WhatsApp."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.channels.base import normalize_e164_digits
from app.database.models import User, UserChannelBinding
from app.services.rbac_service import get_effective_permissions, is_panel_role
from app.services.wuzapi_service import normalize_whatsapp_phone

_WHATSAPP_CHANNEL_ALIASES = frozenset(
    {
        "whatsapp",
        "whatsapp_meta",
        "whatsapp_wuzapi",
        "whatsapp_evolution",
        "meta_whatsapp",
        "wuzapi",
        "evolution",
    }
)


@dataclass
class VerifiedChannelManager:
    """Identidade autenticada no backend para comandos administrativos via canal."""

    user: User
    binding: UserChannelBinding
    permissions: frozenset[str]

    @property
    def can_manage_catalog(self) -> bool:
        return bool(self.binding.can_manage_catalog) and "catalog.write" in self.permissions

    @property
    def can_approve_publish(self) -> bool:
        return bool(self.binding.can_approve_publish) and "catalog.publish_whatsapp" in self.permissions


def _phone_variants(raw: str | None) -> set[str]:
    digits = normalize_e164_digits(raw)
    if not digits:
        return set()
    variants = {digits, f"+{digits}"}
    try:
        variants.add(normalize_whatsapp_phone(digits))
        variants.add(f"+{normalize_whatsapp_phone(digits)}")
    except Exception:
        pass
    return {v for v in variants if v}


def resolve_verified_channel_manager(
    db: Session,
    *,
    channel: str,
    sender_phone_e164: str | None,
    sender_external_id: str | None = None,
) -> VerifiedChannelManager | None:
    """Resolve gestor APENAS a partir de UserChannelBinding verificado no banco + RBAC ativo.

    Nunca confia em declaracoes textuais do usuario como 'sou admin' ou payloads do front.
    """
    chan_norm = (channel or "").strip().lower()
    if chan_norm not in _WHATSAPP_CHANNEL_ALIASES:
        # Web chat e outros canais nao se passam por WhatsApp Manager
        return None

    candidates = _phone_variants(sender_phone_e164) | _phone_variants(sender_external_id)
    if not candidates:
        return None

    bindings = list(
        db.scalars(
            select(UserChannelBinding).where(
                UserChannelBinding.is_verified.is_(True),
                UserChannelBinding.channel.in_(("whatsapp", chan_norm)),
            )
        ).all()
    )
    matched_binding: UserChannelBinding | None = None
    for binding in bindings:
        if _phone_variants(binding.external_id_e164) & candidates:
            matched_binding = binding
            break

    if matched_binding is None:
        return None

    user = db.get(User, matched_binding.user_id)
    if user is None or not user.is_active or not is_panel_role(user.role):
        return None

    perms = frozenset(get_effective_permissions(user))
    if not (matched_binding.can_manage_catalog or matched_binding.can_approve_publish):
        return None

    return VerifiedChannelManager(user=user, binding=matched_binding, permissions=perms)
