"""O que o chat do site oferece ao cliente: ligado ou nao, foto, audio, tempos e a oferta para quem parou de responder."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.core.audit import record_audit_log
from app.database.models import User
from app.exceptions import DomainValidationError
from app.services.panel_settings_service import get_panel_setting, set_panel_setting

_KEY = "site_chat"
DEFAULTS: dict[str, Any] = {
    "enabled": True, "read_image": True, "read_audio": True, "read_wait": 5, "reply_wait": 0, "offer": True, "offer_minutes": 2,
}
# No site a espera tambem recomeca enquanto o cliente digita: da para ser mais curta que no WhatsApp
READ_WAITS = (0, 3, 5, 10, 15, 20, 30)
OFFER_MINUTES = (2, 5, 10, 15, 20, 30)

_CLOSED = {
    "enabled": "O chat do site está desligado no momento.",
    "read_image": "O chat não está recebendo fotos. Escreva o que você procura.",
    "read_audio": "O chat não está recebendo áudios. Escreva sua mensagem.",
}


def site_chat_options(db: Session) -> dict[str, Any]:
    return get_panel_setting(db, _KEY, DEFAULTS)


def save_site_chat_options(
    db: Session, *, options: dict[str, Any], actor: User | None, audit: dict[str, Any] | None = None
) -> None:
    before = site_chat_options(db)
    set_panel_setting(db, _KEY, options, actor=actor)
    record_audit_log(
        db,
        action="site_chat.changed",
        entity_type="installation",
        actor_user=actor,
        before_data=before,
        after_data=options,
        **(audit or {}),
    )
    db.commit()


def check_site_chat(db: Session, feature: str = "enabled") -> None:
    """Esconder o botao nao basta: a pagina aberta antes da mudanca ainda consegue enviar."""
    options = site_chat_options(db)
    for name in ("enabled", feature):
        if not options[name]:
            raise DomainValidationError(_CLOSED[name], details={"code": "SITE_CHAT_OFF", "feature": name})
