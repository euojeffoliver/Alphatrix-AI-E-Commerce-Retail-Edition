"""Agente de relacionamento e campanhas sazonais (prepara e registra sem disparo externo)."""

from __future__ import annotations

from typing import Any

from app.agents.base import bump_iteration, next_trace, run_llm_tool_loop
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool

COMMUNICATION_SYSTEM_PROMPT = (
    "Você é o Communication Agent (Agente de Relacionamento e Campanhas) da ALPHATRIX AI Commerce.\n"
    "Responsabilidades:\n"
    "- Preparar campanhas sazonais e de datas comemorativas (Dia das Mães, Black Friday, Natal, Dia dos Pais, etc.).\n"
    "- Consultar produtos em destaque via search_products para personalizar sugestões comerciais.\n"
    "- Registrar a campanha preparada no banco via prepare_campaign.\n"
    "- Nenhuma mensagem é disparada externamente; deixe claro que a campanha foi preparada e registrada."
)

_SEASON_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("dia das mães", "Dia das Mães"),
    ("dia das maes", "Dia das Mães"),
    ("black friday", "Black Friday"),
    ("natal", "Natal"),
    ("dia dos pais", "Dia dos Pais"),
    ("dia dos namorados", "Dia dos Namorados"),
    ("páscoa", "Páscoa"),
    ("pascoa", "Páscoa"),
    ("aniversário", "Aniversário ALPHATRIX"),
    ("aniversario", "Aniversário ALPHATRIX"),
)


def _detect_season(text: str) -> str:
    lower = text.lower()
    for kw, label in _SEASON_KEYWORDS:
        if kw in lower:
            return label
    return "Campanha Sazonal ALPHATRIX"


def make_communication_node(runtime: AgentRuntime):
    """Create the Communication Agent LangGraph node."""

    def communication_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])

        llm_result = run_llm_tool_loop(
            agent_name="communication",
            system_prompt=COMMUNICATION_SYSTEM_PROMPT,
            state=state,
            runtime=runtime,
        )
        if llm_result is not None:
            reply, new_tools, new_rag = llm_result
            return {
                "assigned_agent": "communication",
                "agent_trace": next_trace(state, "communication"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "rag_context": list(state.get("rag_context") or []) + new_rag,
                "final_response": reply,
                "execution_status": "completed",
            }

        message = state.get("current_message", "")
        season = _detect_season(message)
        new_tools: list[dict[str, Any]] = []

        # Fetch featured in-stock items to personalize the campaign copy
        prod_res = execute_authorized_tool(
            agent_name="communication",
            tool_name="search_products",
            tool_args={"in_stock_only": True, "limit": 3},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(prod_res)
        featured = prod_res.get("data", {}).get("items", []) if prod_res.get("ok") else []
        highlights = (
            ", ".join(f"{p['name']} (R$ {p['price']})" for p in featured[:2])
            if featured
            else "nossa linha selecionada de casa, cozinha e tecnologia"
        )

        template = (
            f"Olá {{nome}}! Chegou o especial {season} na ALPHATRIX! "
            f"Separamos ofertas exclusivas para você, incluindo {highlights}. "
            "Aproveite frete grátis acima de R$ 299,90 e garanta já seus favoritos!"
        )
        camp_res = execute_authorized_tool(
            agent_name="communication",
            tool_name="prepare_campaign",
            tool_args={
                "title": f"Campanha {season} — ALPHATRIX",
                "season_or_event": season,
                "message_template": template,
                "target_segment": "all_customers",
            },
            ctx=runtime.tool_ctx,
        )
        new_tools.append(camp_res)

        if camp_res.get("ok"):
            c = camp_res["data"]
            reply = (
                f"Campanha {c['title']} preparada e registrada com sucesso (codigo #{c['campaign_id']}, status: {c['status']}, "
                "salva para revisao sem disparo externo automatico).\n\n"
                f"Modelo sugerido:\n{c['message_template']}"
            )
        else:
            reply = f"Não foi possível registrar a campanha: {camp_res.get('error')}."

        return {
            "assigned_agent": "communication",
            "agent_trace": next_trace(state, "communication"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "final_response": reply,
            "execution_status": "completed",
        }

    return communication_node
