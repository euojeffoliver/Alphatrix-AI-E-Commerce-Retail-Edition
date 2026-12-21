"""Tratamento deterministico de comandos de aprovacao/rejeicao recebidos via WhatsApp."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.channels.manager_gate import VerifiedChannelManager, _phone_variants
from app.database.models import ApprovalRequest
from app.exceptions import AlphatrixBaseError, AuthorizationError
from app.services import catalog_admin_service
from app.services.security import verify_password

_APPROVAL_CMD_RE = re.compile(
    r"^\s*(aprovar|aprovo|aprovado|rejeitar|rejeito|reprovar|recusar)\b[\s:,-]*(APR-[A-Z0-9]{4,12})(?:\s+(.+))?$",
    re.IGNORECASE | re.DOTALL,
)


def parse_whatsapp_approval_command(text: str) -> tuple[str, str, str | None] | None:
    """Identifica `APROVAR APR-XXXXXX` ou `REJEITAR APR-XXXXXX [motivo]`."""
    match = _APPROVAL_CMD_RE.match((text or "").strip())
    if not match:
        return None
    verb = match.group(1).lower()
    code = match.group(2).upper()
    reason = (match.group(3) or "").strip() or None
    decision = "approve" if verb.startswith("aprov") else "reject"
    return decision, code, reason


def handle_whatsapp_approval_command(
    db: Session,
    *,
    text: str,
    manager: VerifiedChannelManager | None,
) -> dict[str, Any] | None:
    """Executa aprovacao/rejeicao exclusivamente para gestor verificado via WhatsApp."""
    parsed = parse_whatsapp_approval_command(text)
    if parsed is None:
        return None

    if manager is None or not manager.can_approve_publish:
        return {
            "handled": True,
            "ok": False,
            "reply": (
                "Acesso negado: apenas um gestor com vínculo WhatsApp verificado e permissão "
                "de publicação pode aprovar ou rejeitar alterações do catálogo."
            ),
        }

    decision, plain_code, reason = parsed
    hint = plain_code[:6] + "***"

    candidates = list(
        db.scalars(
            select(ApprovalRequest)
            .where(
                ApprovalRequest.state == "PENDING_APPROVAL",
                ApprovalRequest.code_hint == hint,
            )
            .order_by(ApprovalRequest.id.desc())
        ).all()
    )

    matched_approval: ApprovalRequest | None = None
    for ap in candidates:
        if verify_password(plain_code, ap.approval_code_hash):
            matched_approval = ap
            break

    if matched_approval is None:
        return {
            "handled": True,
            "ok": False,
            "reply": (
                f"Código de aprovação '{plain_code}' não encontrado, expirado ou substituído por uma versão mais nova."
            ),
        }

    if matched_approval.approver_phone_e164:
        allowed_phones = _phone_variants(matched_approval.approver_phone_e164)
        sender_phones = _phone_variants(manager.binding.external_id_e164)
        if allowed_phones and not (allowed_phones & sender_phones):
            raise AuthorizationError(
                "Esta solicitação de aprovação foi direcionada a outro número de gestor."
            )

    try:
        res = catalog_admin_service.process_approval_decision(
            db,
            approval_id=matched_approval.id,
            approval_code=plain_code,
            decision=decision,  # type: ignore[arg-type]
            decision_channel="whatsapp",
            approver_user=manager.user,
            rejection_reason=reason,
        )
    except AlphatrixBaseError as exc:
        return {
            "handled": True,
            "ok": False,
            "reply": exc.message,
        }

    if decision == "approve":
        return {
            "handled": True,
            "ok": True,
            "decision": "approve",
            "data": res,
            "reply": (
                f"Publicação aprovada! Produto #{res['product_id']} (versão #{res['version_id']}) "
                f"liberado para a vitrine e catálogo com status {res['workflow_status']}."
            ),
        }

    return {
        "handled": True,
        "ok": True,
        "decision": "reject",
        "data": res,
        "reply": (
            f"Versão #{res['version_id']} do produto #{res['product_id']} rejeitada. "
            f"Estado retornado para {res['workflow_status']}."
        ),
    }
