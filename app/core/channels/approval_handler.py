"""Aprovar ou recusar um produto respondendo no WhatsApp."""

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
    """Le `APROVAR APR-XXXXXX` ou `REJEITAR APR-XXXXXX [motivo]`."""
    match = _APPROVAL_CMD_RE.match((text or "").strip())
    if not match:
        return None
    verb = match.group(1).lower()
    code = match.group(2).upper()
    reason = (match.group(3) or "").strip() or None
    decision = "approve" if verb.startswith("aprov") else "reject"
    return decision, code, reason


def _refused(reply: str) -> dict[str, Any]:
    return {"handled": True, "ok": False, "reply": reply}


def handle_whatsapp_approval_command(
    db: Session,
    *,
    text: str,
    manager: VerifiedChannelManager | None,
) -> dict[str, Any] | None:
    """Aprova ou recusa um produto quando o gestor responde com o codigo.

    Tres travas: o numero e de um gestor verificado, o codigo confere com o guardado
    (so o hash fica no banco) e o pedido foi enviado para aquele numero.
    Devolve None quando a mensagem nao e um comando de aprovacao.
    """
    parsed = parse_whatsapp_approval_command(text)
    if parsed is None:
        return None
    if manager is None or not manager.can_approve_publish:
        return _refused(
            "Acesso negado: apenas um gestor com vínculo WhatsApp verificado e permissão "
            "de publicação pode aprovar ou rejeitar alterações do catálogo."
        )

    decision, code, reason = parsed
    waiting = db.scalars(
        select(ApprovalRequest)
        .where(ApprovalRequest.state == "PENDING_APPROVAL", ApprovalRequest.code_hint == code[:6] + "***")
        .order_by(ApprovalRequest.id.desc())
    ).all()
    approval = next((item for item in waiting if verify_password(code, item.approval_code_hash)), None)
    if approval is None:
        return _refused(
            f"Código de aprovação '{code}' não encontrado, expirado ou substituído por uma versão mais nova."
        )

    if approval.approver_phone_e164:
        allowed_phones = _phone_variants(approval.approver_phone_e164)
        if allowed_phones and not (allowed_phones & _phone_variants(manager.binding.external_id_e164)):
            raise AuthorizationError(
                "Esta solicitação de aprovação foi direcionada a outro número de gestor."
            )

    try:
        result = catalog_admin_service.process_approval_decision(
            db,
            approval_id=approval.id,
            approval_code=code,
            decision=decision,  # type: ignore[arg-type]
            decision_channel="whatsapp",
            approver_user=manager.user,
            rejection_reason=reason,
        )
    except AlphatrixBaseError as exc:
        return _refused(exc.message)

    product, version, state = result["product_id"], result["version_id"], result["workflow_status"]
    reply = (
        f"Publicação aprovada! Produto #{product} (versão #{version}) "
        f"liberado para a vitrine e catálogo com status {state}."
        if decision == "approve"
        else f"Versão #{version} do produto #{product} rejeitada. Estado retornado para {state}."
    )
    return {"handled": True, "ok": True, "decision": decision, "data": result, "reply": reply}
