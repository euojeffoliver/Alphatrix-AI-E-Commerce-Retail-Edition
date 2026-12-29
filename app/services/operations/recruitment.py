"""Banco de talentos. Guarda so o necessario: idade e teste de personalidade ficam de fora."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.database.models import Candidate
from app.exceptions import DomainValidationError

_DISALLOWED_RECRUITMENT_KEYS = frozenset(
    {
        "age",
        "idade",
        "disc",
        "disc_profile",
        "enneagram",
        "enneagram_profile",
        "eneagrama",
    }
)


def register_candidate_logic(
    db: Session,
    *,
    full_name: str,
    email: str | None = None,
    position_applied: str = "Banco de Talentos",
    stock_or_sales_experience: str | None = None,
    phone: str | None = None,
    experience_summary: str | None = None,
    interview_answers: dict[str, Any] | None = None,
    evaluation_summary: str | None = None,
) -> dict[str, Any]:
    """Guarda o candidato no banco de talentos, so com o que a vaga precisa. Idade nao e pedida nem guardada."""
    cleaned_email = (email or "").strip().lower() or "banco-talentos@alphatrix.local"
    if "@" not in cleaned_email:
        raise DomainValidationError("O e-mail do candidato é inválido.", details={"email": email})

    # Descarta quaisquer chaves proibidas (idade/DISC/Eneagrama) mesmo se enviadas por clientes antigos
    answers = {
        k: v
        for k, v in (interview_answers or {}).items()
        if str(k).strip().lower() not in _DISALLOWED_RECRUITMENT_KEYS
    }
    if stock_or_sales_experience:
        answers["stock_or_sales_experience"] = stock_or_sales_experience.strip()

    summary = evaluation_summary or (
        f"Pré-entrevista concluída ({position_applied}). "
        f"Experiência informada: {stock_or_sales_experience or 'registrada no resumo'}. "
        "Armazenado no banco de talentos e encaminhado ao responsável."
    )

    candidate = Candidate(
        full_name=full_name.strip(),
        email=cleaned_email,
        phone=phone,
        position_applied=(position_applied or "Banco de Talentos").strip(),
        experience_summary=experience_summary or stock_or_sales_experience,
        interview_answers_json=answers,
        evaluation_summary=summary,
        status="talent_bank",
    )
    db.add(candidate)
    db.commit()
    db.refresh(candidate)

    return {
        "candidate_id": candidate.id,
        "full_name": candidate.full_name,
        "email": candidate.email,
        "phone": candidate.phone,
        "stock_or_sales_experience": stock_or_sales_experience,
        "position_applied": candidate.position_applied,
        "evaluation_summary": candidate.evaluation_summary,
        "status": candidate.status,
    }
