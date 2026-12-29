"""Servico central de trilha de auditoria (AuditLog) com redacao automatica de segredos."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import AuditLog, User

_SENSITIVE_KEY_MARKERS = (
    "password",
    "secret",
    "token",
    "api_key",
    "recovery",
    "totp_secret",
    "authorization",
)


def _redact_value(value: Any, *, key_name: str = "") -> Any:
    lowered = key_name.lower()
    if any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _redact_value(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def redact_audit_payload(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """Remove campos sensiveis antes de persistir snapshots no AuditLog."""
    if payload is None:
        return None
    return _redact_value(payload)  # type: ignore[return-value]


def record_audit_log(
    db: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: str | int | None = None,
    actor_user: User | None = None,
    actor_role: str | None = None,
    actor_channel: str = "web_admin",
    actor_identifier: str | None = None,
    before_data: dict[str, Any] | None = None,
    after_data: dict[str, Any] | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    commit: bool = False,
) -> AuditLog:
    """Anota quem mudou o que. O registro so cresce: nada nele e editado."""
    entry = AuditLog(
        actor_user_id=actor_user.id if actor_user is not None else None,
        actor_role=actor_role or (actor_user.role if actor_user is not None else None),
        actor_channel=actor_channel,
        actor_identifier=actor_identifier or (actor_user.email if actor_user is not None else None),
        action=action[:80],
        entity_type=entity_type[:64],
        entity_id=str(entity_id)[:64] if entity_id is not None else None,
        before_json=redact_audit_payload(before_data),
        after_json=redact_audit_payload(after_data),
        request_id=request_id[:64] if request_id else None,
        ip_address=ip_address[:64] if ip_address else None,
    )
    db.add(entry)
    if commit:
        db.commit()
    else:
        db.flush()
    return entry
