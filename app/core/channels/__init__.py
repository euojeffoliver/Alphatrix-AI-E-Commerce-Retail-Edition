"""Adaptadores multicanal e autenticacao de gestores externos."""

from app.core.channels.adapters import (
    EvolutionAPIAdapter,
    InstagramChannelAdapter,
    WuzapiChannelAdapter,
)
from app.core.channels.approval_handler import (
    handle_whatsapp_approval_command,
    parse_whatsapp_approval_command,
)
from app.core.channels.base import (
    ChannelAdapter,
    IncomingChannelMessage,
    format_e164_plus,
    normalize_e164_digits,
)
from app.core.channels.manager_gate import (
    VerifiedChannelManager,
    resolve_verified_channel_manager,
)
from app.core.channels.whatsapp_cloud import (
    MetaWhatsAppCloudAdapter,
    parse_meta_whatsapp_payload,
    verify_meta_signature,
    verify_meta_webhook_challenge,
)

__all__ = [
    "ChannelAdapter",
    "EvolutionAPIAdapter",
    "IncomingChannelMessage",
    "InstagramChannelAdapter",
    "MetaWhatsAppCloudAdapter",
    "VerifiedChannelManager",
    "WuzapiChannelAdapter",
    "format_e164_plus",
    "handle_whatsapp_approval_command",
    "normalize_e164_digits",
    "parse_meta_whatsapp_payload",
    "parse_whatsapp_approval_command",
    "resolve_verified_channel_manager",
    "verify_meta_signature",
    "verify_meta_webhook_challenge",
]
