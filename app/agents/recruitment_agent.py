"""Agente de vagas: uma entrevista curta, com nome, contato e experiencia."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import extract_email, extract_json_fields_with_llm
from app.agents.fact_check import without_questions
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn

_NAME_PATTERN = re.compile(
    r"(?:meu nome [ée]|me chamo|nome\s*[:\-]|sou\s+(?:o|a)?)\s*"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){1,3})",
    re.IGNORECASE,
)
_POSITION_PATTERN = re.compile(
    r"(?:vaga\s+de|cargo\s+de|para\s+a\s+vaga\s+de|candidatar\s+(?:a|para))\s+([A-ZÀ-Ÿa-zà-ÿ0-9\s/-]{3,60})",
    re.IGNORECASE,
)
_PHONE_PATTERN = re.compile(r"(?:\+?55\s*)?(?:\(?\d{2}\)?\s*)?\d{4,5}[-\s]?\d{4}")
_AGE_MENTION_SCRUB_RE = re.compile(
    r"(?:,?\s*\b(?:tenho|com|idade\s*[:\-]?)\s*\d{2}\s*(?:anos)?\b|,?\s*\b\d{2}\s*anos\b)",
    re.IGNORECASE,
)

_NON_NAME_WORDS = {
    "quero", "proposta", "emprego", "vaga", "trabalhar", "curriculo", "currículo",
    "estoque", "vendas", "trabalhei", "nunca", "tenho", "anos", "idade", "sim", "nao",
    "não", "com", "sem", "experiencia", "experiência", "loja", "atendimento", "entrevista",
}


def _strip_age_mentions(text: str) -> str:
    """Remove mencoes espontaneas de idade para manter minimizacao de dados (LGPD)."""
    cleaned = _AGE_MENTION_SCRUB_RE.sub("", text or "")
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;])", r"\1", cleaned)
    return cleaned.strip(" ,;")


def _extract_candidate_name(text: str) -> str | None:
    m = _NAME_PATTERN.search(text)
    if m:
        raw = re.split(
            r"[,;\n]|\b(?:tenho|idade|meu|minha|e-mail|email|telefone|whatsapp|quero|j[aá]|trabalhei|trabalho|estou)\b",
            m.group(1).strip(),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .:-")
        raw = re.sub(r"\s+e$", "", raw, flags=re.IGNORECASE)
        if len(raw.split()) >= 2:
            return raw.title()

    for part in re.split(r"[,;\n]+", text):
        cleaned = part.strip(" .:-")
        words = cleaned.split()
        if 2 <= len(words) <= 4 and all(w.isalpha() for w in words):
            if not any(w.lower() in _NON_NAME_WORDS for w in words):
                return " ".join(words).title()
    return None


def _extract_stock_or_sales(text: str) -> str | None:
    lower = text.lower()
    has_exp_cue = any(
        kw in lower
        for kw in (
            "estoque", "vendas", "vendedor", "vendedora", "atendimento", "caixa",
            "reposi", "trabalhei", "nunca trabalhei", "primeiro emprego",
            "sem experiência", "sem experiencia", "não trabalhei", "nao trabalhei",
            "já atuei", "ja atuei", "experiência", "experiencia",
        )
    )
    if has_exp_cue:
        return _strip_age_mentions(text)
    return None


def make_recruitment_node(runtime: AgentRuntime):
    """Cria o no de vagas: junta nome, contato e experiencia, e guarda no banco de talentos."""

    def recruitment_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("recruitment", state, runtime)
        # O que ele perguntou nao e resposta da pre-entrevista
        told = without_questions(turn.message)
        draft: dict[str, Any] = dict(turn.memory.get("recruitment_draft") or {})
        _note_message(turn, draft, told)
        if runtime.llm is not None and not _is_complete(draft):
            _note_with_ai(turn, draft)
        answer = _strip_age_mentions(told)
        draft["raw_answers"] = [*(draft.get("raw_answers") or []), *([answer] if answer else [])][-6:]
        return _register(turn, draft) if _is_complete(draft) else _ask_missing(turn, draft)

    return recruitment_node


def _is_complete(draft: dict[str, Any]) -> bool:
    """Bastam nome (ou e-mail) e experiencia. Idade nunca e pedida."""
    return bool((draft.get("full_name") or draft.get("email")) and draft.get("stock_or_sales_experience"))


def _note_message(turn: AgentTurn, draft: dict[str, Any], told: str) -> None:
    phone = _PHONE_PATTERN.search(turn.message)
    position = _POSITION_PATTERN.search(turn.message)
    experience, before = _extract_stock_or_sales(told), draft.get("stock_or_sales_experience")
    if experience and before and experience not in before:
        experience = f"{before} | {experience}"
    said = {
        "full_name": _extract_candidate_name(turn.message),
        "email": extract_email(turn.message),
        "phone": phone.group(0).strip() if phone else None,
        "stock_or_sales_experience": experience,
        "position_applied": position.group(1).strip().rstrip(".,;") if position else None,
    }
    draft.update({key: value for key, value in said.items() if value})


def _note_with_ai(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """A IA so preenche o que as regras nao acharam, sem idade nem perfil de comportamento."""
    fields = extract_json_fields_with_llm(
        runtime=turn.runtime,
        extraction_goal=(
            "Extraia nome, contato e experiência profissional do candidato para o banco de talentos da ALPHATRIX. "
            "Não extraia idade nem perfil comportamental."
        ),
        state=turn.state,
        schema_hint=(
            '{"full_name": "nome informado ou null", '
            '"email": "email valido ou null", '
            '"phone": "telefone/whatsapp informado ou null", '
            '"stock_or_sales_experience": "resumo da experiencia com estoque/vendas/atendimento ou null", '
            '"position_applied": "cargo desejado ou null"}'
        ),
        include_history=bool(turn.memory.get("recruitment_in_progress")),
    )

    def text(key: str) -> str:
        return str(fields.get(key) or "").strip()

    name, phone = text("full_name"), _PHONE_PATTERN.search(text("phone"))
    is_name = 2 <= len(name) <= 80 and name.lower() not in _NON_NAME_WORDS and not any(c.isdigit() for c in name)
    read = {
        "full_name": name.title() if is_name else None,
        "email": extract_email(text("email")),
        "phone": phone.group(0).strip() if phone else None,
        "stock_or_sales_experience": _strip_age_mentions(text("stock_or_sales_experience"))[:260],
        "position_applied": text("position_applied")[:80],
    }
    draft.update({key: value for key, value in read.items() if value and not draft.get(key)})


def _ask_missing(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    missing: list[str] = []
    if not draft.get("full_name") and not draft.get("email"):
        missing.append("Seu nome completo")
    if not draft.get("stock_or_sales_experience"):
        missing.append("Se você já trabalhou com estoque, vendas ou atendimento (resumo rápido)")
    if not draft.get("email") and not draft.get("phone"):
        missing.append("Um e-mail ou telefone para contato (opcional)")
    intro = (
        "Anotado! Para finalizar seu cadastro no banco de talentos, falta só:"
        if turn.memory.get("recruitment_in_progress")
        else "Que bom ter interesse em trabalhar na ALPHATRIX! Para cadastrar no banco de talentos, informe:"
    )
    reply = turn.write(
        "Você é o atendente de RH / recrutamento da loja ALPHATRIX respondendo em NO MÁXIMO 2 ou 3 linhas curtas.\n"
        "Não peça idade nem faça perguntas de perfil psicológico/comportamental.\n"
        f"Falta informar apenas: {missing}.",
        f"{intro} {'; '.join(missing)}.",
    )
    return turn.reply(
        reply, extracted_entities=turn.remember(recruitment_in_progress=True, recruitment_draft=draft)
    )


def _register(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    name = draft.get("full_name") or draft["email"].split("@")[0].replace(".", " ").title()
    experience, answers = draft["stock_or_sales_experience"], draft["raw_answers"]
    registered = turn.use(
        "register_candidate",
        full_name=name,
        email=draft.get("email"),
        phone=draft.get("phone"),
        position_applied=draft.get("position_applied") or "Banco de Talentos (Estoque / Vendas)",
        stock_or_sales_experience=experience,
        experience_summary=" ".join(answers).strip(),
        interview_answers={"full_name": name, "stock_or_sales_experience": experience, "responses": answers},
    )
    known: dict[str, Any] = {"recruitment_in_progress": False, "recruitment_draft": {}}
    if not registered.get("ok"):
        return turn.reply(
            f"Não foi possível concluir o registro da pré-entrevista: {registered.get('error')}.",
            extracted_entities=turn.remember(**known),
        )
    data = registered["data"]
    reply = turn.write(
        "Você é o atendente de RH / recrutamento da ALPHATRIX respondendo em NO MÁXIMO 3 linhas curtas.\n"
        "Confirme que o cadastro foi salvo no banco de talentos e avise com educação que no momento não estamos precisando, "
        "mas o perfil profissional ficará guardado para futuras vagas. Não mencione idade, DISC ou Eneagrama.",
        f"Obrigado, {data['full_name']}! Cadastro #{data['candidate_id']} salvo no nosso banco de talentos ({data['position_applied']}).\n"
        "No momento não estamos precisando para contratação imediata, mas seus dados profissionais ficaram registrados para futuras vagas.",
        required=["banco de talentos"],
    )
    return turn.reply(reply, extracted_entities=turn.remember(**known, last_completed_workflow="recruitment"))
