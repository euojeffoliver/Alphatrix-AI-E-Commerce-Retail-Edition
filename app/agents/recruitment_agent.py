"""Agente de recrutamento: pre-entrevista (nome, idade, estoque/vendas), DISC, Eneagrama e banco de talentos."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_email,
    extract_json_fields_with_llm,
    humanize_agent_reply,
    next_trace,
)
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool

RECRUITMENT_SYSTEM_PROMPT = (
    "Você é o Agente de Recrutamento da AKITEM. Conduza a pré-entrevista coletando nome, idade, "
    "se já trabalhou com estoque ou vendas e breve perfil comportamental para análise DISC e Eneagrama. "
    "Armazene no banco de talentos e informe educadamente que no momento não há vaga aberta, mas ficará "
    "salvo no banco de talentos e encaminhado ao responsável. Sem emojis e sem markdown."
)

_NAME_PATTERN = re.compile(
    r"(?:meu nome [ée]|me chamo|nome\s*[:\-]|sou\s+(?:o|a)?)\s*"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){1,3})",
    re.IGNORECASE,
)
_AGE_PATTERN = re.compile(
    r"(?:tenho\s+|idade\s*[:\-]?\s*|\b)(\d{2})\s*(?:anos\b)?",
    re.IGNORECASE,
)
_POSITION_PATTERN = re.compile(
    r"(?:vaga\s+de|cargo\s+de|para\s+a\s+vaga\s+de|candidatar\s+(?:a|para))\s+([A-ZÀ-Ÿa-zà-ÿ0-9\s/-]{3,60})",
    re.IGNORECASE,
)

_NON_NAME_WORDS = {
    "quero", "proposta", "emprego", "vaga", "trabalhar", "curriculo", "currículo",
    "estoque", "vendas", "trabalhei", "nunca", "tenho", "anos", "idade", "sim", "nao",
    "não", "com", "sem", "experiencia", "experiência", "loja", "atendimento", "entrevista",
}


def _extract_candidate_name(text: str) -> str | None:
    m = _NAME_PATTERN.search(text)
    if m:
        raw = re.split(
            r"[,;\n]|\b(?:tenho|idade|meu|minha|e-mail|email|quero|j[aá]|trabalhei|trabalho|estou)\b",
            m.group(1).strip(),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" .:-")
        if len(raw.split()) >= 2:
            return raw.title()

    for part in re.split(r"[,;\n]+", text):
        cleaned = part.strip(" .:-")
        words = cleaned.split()
        if 2 <= len(words) <= 4 and all(w.isalpha() for w in words):
            if not any(w.lower() in _NON_NAME_WORDS for w in words):
                return " ".join(words).title()
    return None


def _extract_age(text: str) -> int | None:
    # Prefere padrao explicito "XX anos" ou "tenho XX" ou "idade: XX"
    explicit = re.search(
        r"(?:tenho\s+(\d{2})\b|idade\s*[:\-]?\s*(\d{2})\b|\b(\d{2})\s*anos\b)",
        text,
        re.IGNORECASE,
    )
    if explicit:
        val = int(explicit.group(1) or explicit.group(2) or explicit.group(3))
        if 14 <= val <= 85:
            return val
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
        return text.strip()
    return None


def make_recruitment_node(runtime: AgentRuntime):
    """Cria o no de recrutamento com pre-entrevista multi-turno, DISC/Eneagrama e banco de talentos."""

    def recruitment_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}
        message = state.get("current_message", "").strip()
        new_tools: list[dict[str, Any]] = []

        draft: dict[str, Any] = dict(recent_entities.get("recruitment_draft") or {})
        found_name = _extract_candidate_name(message)
        found_age = _extract_age(message)
        found_email = extract_email(message)
        found_exp = _extract_stock_or_sales(message)
        pos_match = _POSITION_PATTERN.search(message)

        if found_name:
            draft["full_name"] = found_name
        if found_age is not None:
            draft["age"] = found_age
        if found_email:
            draft["email"] = found_email
        if found_exp:
            prev_exp = draft.get("stock_or_sales_experience")
            draft["stock_or_sales_experience"] = (
                f"{prev_exp} | {found_exp}" if prev_exp and found_exp not in prev_exp else found_exp
            )
        if pos_match:
            draft["position_applied"] = pos_match.group(1).strip().rstrip(".,;")

        # Se faltar dados da pre-entrevista, extrai naturalmente da conversa via Gemini
        if runtime.llm is not None and not (
            (draft.get("full_name") or draft.get("email"))
            and (draft.get("age") is not None or draft.get("email"))
            and draft.get("stock_or_sales_experience")
        ):
            llm_fields = extract_json_fields_with_llm(
                runtime=runtime,
                extraction_goal=(
                    "Extraia dados do candidato em pré-entrevista de emprego para a loja AKITEM."
                ),
                state=state,
                schema_hint=(
                    '{"full_name": "nome informado ou null", '
                    '"age": "idade inteira entre 16 e 80 ou null", '
                    '"email": "email valido ou null", '
                    '"stock_or_sales_experience": "resumo da experiencia com estoque/vendas ou null", '
                    '"position_applied": "cargo desejado ou null"}'
                ),
                include_history=bool(recent_entities.get("recruitment_in_progress")),
            )
            if not draft.get("full_name") and llm_fields.get("full_name"):
                cand = str(llm_fields["full_name"]).strip()
                if 2 <= len(cand) <= 80 and cand.lower() not in _NON_NAME_WORDS and not any(c.isdigit() for c in cand):
                    draft["full_name"] = cand.title()
            if draft.get("age") is None and llm_fields.get("age") is not None:
                try:
                    age_val = int(str(llm_fields["age"]).strip())
                    if 16 <= age_val <= 80:
                        draft["age"] = age_val
                except ValueError:
                    pass
            if not draft.get("email") and llm_fields.get("email"):
                parsed_em = extract_email(str(llm_fields["email"]))
                if parsed_em:
                    draft["email"] = parsed_em
            if not draft.get("stock_or_sales_experience") and llm_fields.get("stock_or_sales_experience"):
                draft["stock_or_sales_experience"] = str(llm_fields["stock_or_sales_experience"]).strip()[:260]
            if not draft.get("position_applied") and llm_fields.get("position_applied"):
                draft["position_applied"] = str(llm_fields["position_applied"]).strip()[:80]

        # Acumula todas as respostas da pre-entrevista para enriquecer a leitura DISC e Eneagrama
        answers_list: list[str] = list(draft.get("raw_answers") or [])
        if message:
            answers_list.append(message)
        draft["raw_answers"] = answers_list[-6:]

        # Aceita concluir quando temos nome + (idade OU email) + relato sobre estoque/vendas
        has_name = bool(draft.get("full_name") or draft.get("email"))
        has_age_or_contact = draft.get("age") is not None or bool(draft.get("email"))
        has_exp = bool(draft.get("stock_or_sales_experience"))

        if not (has_name and has_age_or_contact and has_exp):
            missing: list[str] = []
            if not has_name:
                missing.append("Seu nome completo")
            if draft.get("age") is None:
                missing.append("Sua idade")
            if not has_exp:
                missing.append(
                    "Se você já trabalhou com estoque ou com vendas (e um breve resumo de como costuma atuar no trabalho)"
                )

            intro = (
                "Que ótimo saber do seu interesse em trabalhar conosco na AKITEM. "
                "Vou encaminhar seu contato para o setor responsável, que faz uma rápida pré-entrevista por aqui mesmo."
                if len(answers_list) <= 1
                else "Obrigado pelas informações já enviadas. Para finalizar sua pré-entrevista e montar seu perfil, falta só informar:"
            )
            missing_block = "\n".join(f"- {item}" for item in missing)
            fallback_ask = f"{intro}\n\nPor favor, me informe:\n{missing_block}"
            reply = humanize_agent_reply(
                agent_name="recruitment",
                role_instruction=(
                    "Você é o atendente de RH / recrutamento da loja AKITEM conduzindo uma pré-entrevista simpática.\n"
                    f"Dados que AINDA FALTAM: {missing}.\n"
                    "Converse naturalmente, reconheça brevemente o que a pessoa já contou e peça com cordialidade "
                    "apenas as informações pendentes (nome, idade e se já atuou com estoque ou vendas)."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=fallback_ask,
            )

            extracted = dict(state.get("extracted_entities") or {})
            extracted["recruitment_in_progress"] = True
            extracted["recruitment_draft"] = draft
            return {
                "assigned_agent": "recruitment",
                "agent_trace": next_trace(state, "recruitment"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "final_response": reply,
                "execution_status": "completed",
            }

        full_name = draft.get("full_name") or (
            draft["email"].split("@")[0].replace(".", " ").title()
            if draft.get("email")
            else "Candidato AKITEM"
        )
        position = draft.get("position_applied") or "Banco de Talentos AKITEM (Estoque / Vendas)"
        combined_answers = " ".join(draft.get("raw_answers") or [message])

        reg_res = execute_authorized_tool(
            agent_name="recruitment",
            tool_name="register_candidate",
            tool_args={
                "full_name": full_name,
                "email": draft.get("email"),
                "position_applied": position,
                "age": draft.get("age"),
                "stock_or_sales_experience": draft.get("stock_or_sales_experience"),
                "experience_summary": combined_answers,
                "interview_answers": {
                    "full_name": full_name,
                    "age": draft.get("age"),
                    "stock_or_sales_experience": draft.get("stock_or_sales_experience"),
                    "responses": draft.get("raw_answers"),
                },
            },
            ctx=runtime.tool_ctx,
        )
        new_tools.append(reg_res)

        extracted = dict(state.get("extracted_entities") or {})
        extracted["recruitment_in_progress"] = False
        extracted["recruitment_draft"] = {}

        if reg_res.get("ok"):
            cdata = reg_res["data"]
            age_line = f"Idade: {cdata['age']} anos\n" if cdata.get("age") is not None else ""
            fallback_done = (
                f"Muito obrigado pelo envio dos seus dados, {cdata['full_name']}.\n\n"
                f"Cadastro registrado no sistema (#{cdata['candidate_id']}):\n"
                f"{age_line}"
                f"Perfil comportamental preliminar DISC: {cdata['disc_profile']}\n"
                f"Referência preliminar Eneagrama: {cdata['enneagram_profile']}\n\n"
                "Suas respostas foram armazenadas no nosso sistema e encaminhadas para o responsável. "
                "Neste momento não estamos precisando para contratação imediata, mas o seu perfil "
                "ficará salvo no nosso banco de talentos para futuras oportunidades na AKITEM."
            )
            extracted["last_completed_workflow"] = "recruitment"
            reply = humanize_agent_reply(
                agent_name="recruitment",
                role_instruction=(
                    "Você é o atendente de RH da AKITEM agradecendo o candidato pela pré-entrevista.\n"
                    "Apresente de forma humana e cordial a leitura comportamental preliminar (DISC e Eneagrama), "
                    "agradeça pelo envio dos dados e diga com educação que neste momento não estamos precisando para contratação imediata, "
                    "mas o perfil ficará salvo no banco de talentos e encaminhado ao responsável."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=fallback_done,
                required_tokens=["DISC", "Eneagrama", "banco de talentos"],
            )
        else:
            reply = f"Não foi possível concluir o registro da pré-entrevista: {reg_res.get('error')}."

        return {
            "assigned_agent": "recruitment",
            "agent_trace": next_trace(state, "recruitment"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "extracted_entities": extracted,
            "final_response": reply,
            "execution_status": "completed",
        }

    return recruitment_node
