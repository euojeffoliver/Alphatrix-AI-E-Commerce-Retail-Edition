"""Agente institucional: horarios, endereco, politicas da loja e Grupo Fidelidade."""

from __future__ import annotations

from typing import Any

from app.agents.base import bump_iteration, humanize_agent_reply, next_trace, run_llm_tool_loop
from app.agents.state import AgentRuntime, AgentState
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import format_brasilia_clock_context
from app.tools.registry import execute_authorized_tool

INSTITUTIONAL_PROFILE = {
    "brand": "ALPHATRIX AI Commerce (Grupo Fidelidade)",
    "address": "Av. Paulista, 1500 — Bela Vista, São Paulo - SP, CEP 01310-100",
    "hours": "Segunda a Sexta das 09h às 19h | Sábados das 09h às 14h (fechado aos domingos e feriados)",
    "grupo_fidelidade": (
        "O Grupo Fidelidade reúne a operação varejista da ALPHATRIX com foco em utilidades, "
        "tecnologia, atendimento humanizado e programa de relacionamento com benefícios exclusivos "
        "para clientes recorrentes."
    ),
    "support_channels": "Atendimento digital 24/7 via assistente inteligente e equipe humana em horário comercial.",
}

INSTITUTIONAL_SYSTEM_PROMPT = (
    "Você é o Institutional Agent (Agente Institucional) da ALPHATRIX AI Commerce / Grupo Fidelidade.\n"
    f"Dados institucionais oficiais:\n"
    f"- Marca: {INSTITUTIONAL_PROFILE['brand']}\n"
    f"- Endereço: {INSTITUTIONAL_PROFILE['address']}\n"
    f"- Horário de funcionamento: {INSTITUTIONAL_PROFILE['hours']}\n"
    f"- Grupo Fidelidade: {INSTITUTIONAL_PROFILE['grupo_fidelidade']}\n"
    "- Quando perguntarem a hora atual, data de hoje ou se a loja está aberta agora, informe exatamente a hora oficial de Brasília fornecida no relógio do sistema.\n"
    "- Consulte search_knowledge_base quando houver dúvidas adicionais sobre políticas ou manuais em PDF."
)


def _build_natural_greeting_reply(message: str, media_context: dict[str, Any] | None = None) -> str:
    """Responde cumprimentos e imagens festivas de forma humana e educada, sem forcar venda."""
    lower = f"{message} {(media_context or {}).get('summary', '')}".lower()
    if "natal" in lower:
        return (
            "Feliz Natal para você e toda a sua família. Desejamos muitas alegrias e boas festas. "
            "Se precisar de qualquer informação da loja ALPHATRIX, estou por aqui."
        )
    if "páscoa" in lower or "pascoa" in lower:
        return (
            "Feliz Páscoa para você e sua família. Desejamos um ótimo feriado. "
            "Quando precisar de algo da loja ALPHATRIX, é só chamar por aqui."
        )
    if "ano novo" in lower:
        return (
            "Feliz Ano Novo para você. Que seja um ano excelente. "
            "Sempre que precisar falar com a ALPHATRIX, estou à disposição por aqui."
        )
    if "dia das mães" in lower or "dia das maes" in lower:
        return "Feliz Dia das Mães. Desejamos um dia muito especial. Qualquer dúvida sobre a ALPHATRIX, estou por aqui."
    if "dia dos pais" in lower:
        return "Feliz Dia dos Pais. Desejamos um dia excelente. Qualquer coisa que precisar, é só me chamar."
    if "bom dia" in lower:
        return "Bom dia! Tudo ótimo por aqui, e com você? Quando precisar de alguma informação da loja ALPHATRIX, é só chamar."
    if "boa tarde" in lower:
        return "Boa tarde! Tudo bem por aí? Se precisar tirar alguma dúvida sobre a ALPHATRIX, estou por aqui."
    if "boa noite" in lower:
        return "Boa noite! Espero que esteja tudo bem com você. Quando precisar de qualquer coisa da ALPHATRIX, pode mandar mensagem."
    if "fim de semana" in lower or "final de semana" in lower or "boa semana" in lower:
        return "Obrigado! Desejo uma ótima semana para você também. Qualquer coisa que precisar da ALPHATRIX, estou à disposição."
    return "Olá! Tudo bem por aqui, obrigado pela mensagem. Se precisar consultar algo da loja ALPHATRIX, é só me falar."


def _resolve_store_profile(runtime: AgentRuntime) -> dict[str, str]:
    db = getattr(getattr(runtime, "tool_ctx", None), "db", None)
    cfg = get_store_settings_snapshot(db)
    hours = cfg.get("business_hours") or {}
    mon_fri = hours.get("mon_fri", "09h às 19h")
    sat = hours.get("saturday", "09h às 14h")
    sun = hours.get("sunday", "fechado")
    brand = cfg.get("legal_name") or cfg.get("store_name") or INSTITUTIONAL_PROFILE["brand"]
    return {
        "store_name": cfg.get("store_name") or "ALPHATRIX",
        "brand": brand,
        "address": cfg.get("address") or INSTITUTIONAL_PROFILE["address"],
        "hours": f"Segunda a Sexta das {mon_fri} | Sábados das {sat} (Domingo: {sun})",
        "support_channels": cfg.get("support_channels") or INSTITUTIONAL_PROFILE["support_channels"],
        "grupo_fidelidade": INSTITUTIONAL_PROFILE["grupo_fidelidade"],
    }


def make_institutional_node(runtime: AgentRuntime):
    """Create the Institutional Agent LangGraph node."""

    def institutional_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        existing_rag = list(state.get("rag_context") or [])
        profile = _resolve_store_profile(runtime)
        store_name = profile["store_name"]

        # Mensagens casuais ('Bom dia', 'Feliz Pascoa', 'ok', figurinhas): responde naturalmente sem empurrar venda
        if state.get("intent") == "casual_greeting":
            fallback = _build_natural_greeting_reply(
                state.get("current_message", ""),
                state.get("media_context") or {},
            )
            if store_name != "ALPHATRIX":
                fallback = fallback.replace("ALPHATRIX", store_name)
            reply = humanize_agent_reply(
                agent_name="institutional",
                role_instruction=(
                    f"Você é o atendente da loja {store_name} respondendo uma saudação casual, data festiva ou despedida/agradecimento. "
                    "Responda de maneira leve, educada e natural, como um ser humano no chat da loja, "
                    "sem tentar forçar ou empurrar venda."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=fallback,
            )
            return {
                "assigned_agent": "institutional",
                "agent_trace": next_trace(state, "institutional"),
                "iteration_count": iteration,
                "tool_results": existing_tools,
                "rag_context": existing_rag,
                "final_response": reply,
                "execution_status": "completed",
            }

        dynamic_prompt = (
            f"Você é o Institutional Agent (Agente Institucional) da {profile['brand']}.\n"
            f"Dados institucionais oficiais:\n"
            f"- Marca: {profile['brand']}\n"
            f"- Endereço: {profile['address']}\n"
            f"- Horário de funcionamento: {profile['hours']}\n"
            f"- Atendimento: {profile['support_channels']}\n"
            f"- Sempre mencione o nome da loja ({profile['store_name']}) ao informar endereço ou horários.\n"
            "- Quando perguntarem a hora atual, data de hoje ou se a loja está aberta agora, informe exatamente a hora oficial de Brasília fornecida no relógio do sistema.\n"
            "- Consulte search_knowledge_base quando houver dúvidas adicionais sobre políticas ou manuais em PDF."
        )
        llm_result = run_llm_tool_loop(
            agent_name="institutional",
            system_prompt=dynamic_prompt,
            state=state,
            runtime=runtime,
        )
        if llm_result is not None:
            reply, new_tools, new_rag = llm_result
            return {
                "assigned_agent": "institutional",
                "agent_trace": next_trace(state, "institutional"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "rag_context": existing_rag + new_rag,
                "final_response": reply,
                "execution_status": "completed",
            }

        message = state.get("current_message", "")
        new_tools: list[dict[str, Any]] = []
        new_rag: list[dict[str, Any]] = []

        kb_res = execute_authorized_tool(
            agent_name="institutional",
            tool_name="search_knowledge_base",
            tool_args={"query": message, "k": 2},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(kb_res)
        rag_hits = kb_res.get("data", {}).get("results", []) if kb_res.get("ok") else []
        new_rag.extend(rag_hits)

        extra_doc = ""
        if rag_hits:
            extra_doc = (
                "\n\nComplemento da base documental:\n"
                + "\n".join(
                    f"- [{h.get('original_filename') or h.get('filename')}, p. {h.get('page')}]: "
                    f"{str(h.get('excerpt', ''))[:200]}"
                    for h in rag_hits
                )
            )

        institutional_extra = (
            f"Grupo Fidelidade: {profile['grupo_fidelidade']}\n"
            if store_name == "ALPHATRIX"
            else ""
        )
        reply = (
            f"{profile['brand']}\n"
            f"{format_brasilia_clock_context()}\n"
            f"Horário de funcionamento: {profile['hours']}\n"
            f"Endereço: {profile['address']}\n"
            f"{institutional_extra}"
            f"Atendimento: {profile['support_channels']}"
            f"{extra_doc}"
        )
        return {
            "assigned_agent": "institutional",
            "agent_trace": next_trace(state, "institutional"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "rag_context": existing_rag + new_rag,
            "final_response": reply,
            "execution_status": "completed",
        }

    return institutional_node
