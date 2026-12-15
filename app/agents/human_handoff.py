"""No de escalonamento humano que preserva todo o contexto da conversa para a equipe."""

from __future__ import annotations

from typing import Any

from app.agents.base import bump_iteration, extract_phone, next_trace
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool


def make_human_handoff_node(runtime: AgentRuntime):
    """Create the Human-in-the-Loop LangGraph node."""

    def human_handoff_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}

        reason = state.get("handoff_reason") or "Solicitação de atendimento humano"
        priority = state.get("handoff_priority") or "medium"
        current_message = state.get("current_message", "")
        session_id = str(state.get("session_id") or "")
        prior_response = (state.get("final_response") or "").strip()
        is_after_exchange = bool(prior_response and state.get("assigned_agent") == "exchange")

        # Captura o numero silenciosamente do canal WhatsApp, cadastro ou historico sem perguntar ao cliente
        captured_phone = extract_phone(current_message) or recent_entities.get("whatsapp_sender_phone")
        if not captured_phone and session_id.startswith("wuzapi_"):
            digits = session_id.removeprefix("wuzapi_")
            if digits.isdigit():
                captured_phone = digits
        captured_name = (
            runtime.tool_ctx.user.full_name
            if runtime.tool_ctx.user is not None and runtime.tool_ctx.user.full_name
            else recent_entities.get("customer_name")
        )

        prior_trace = " -> ".join(state.get("agent_trace") or [])
        recent_history = " | ".join(
            f"{m.get('sender')}: {str(m.get('content', ''))[:140]}"
            for m in state.get("messages", [])[-4:]
        )

        context_summary = (
            f"Sessão: {session_id} | Rota: {prior_trace} | "
            f"Intenção: {state.get('intent')} | Última mensagem: {current_message}"
        )
        if recent_history:
            context_summary += f" | Histórico recente: {recent_history}"

        handoff_res = execute_authorized_tool(
            agent_name="human_handoff",
            tool_name="create_human_handoff",
            tool_args={
                "reason": reason,
                "context_summary": context_summary,
                "priority": priority,
                "customer_phone": str(captured_phone) if captured_phone else None,
                "customer_name": str(captured_name) if captured_name else None,
                "last_message": current_message[:500] if current_message else None,
                "channel": str(state.get("channel") or ""),
                "dispatch_whatsapp": not is_after_exchange,
            },
            ctx=runtime.tool_ctx,
        )
        new_tools = existing_tools + [handoff_res]
        handoff_id = handoff_res.get("data", {}).get("handoff_id") if handoff_res.get("ok") else None

        final_reply = (
            prior_response
            if is_after_exchange
            else "Tudo bem, vou te passar para um atendente humano."
        )

        return {
            "assigned_agent": state.get("assigned_agent") or "human_handoff",
            "agent_trace": next_trace(state, "human_handoff"),
            "iteration_count": iteration,
            "tool_results": new_tools,
            "requires_human_handoff": True,
            "handoff_id": handoff_id,
            "execution_status": "escalated",
            "final_response": final_reply,
        }

    return human_handoff_node
