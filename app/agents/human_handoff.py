"""No de escalonamento humano que preserva todo o contexto da conversa para a equipe."""

from __future__ import annotations

from typing import Any

from app.agents.base import bump_iteration, next_trace
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool


def make_human_handoff_node(runtime: AgentRuntime):
    """Create the Human-in-the-Loop LangGraph node."""

    def human_handoff_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])

        reason = state.get("handoff_reason") or "Solicitação encaminhada para atendimento humano"
        priority = state.get("handoff_priority") or "medium"
        current_message = state.get("current_message", "")
        prior_trace = " -> ".join(state.get("agent_trace") or [])
        recent_history = " | ".join(
            f"{m.get('sender')}: {str(m.get('content', ''))[:140]}"
            for m in state.get("messages", [])[-4:]
        )

        context_summary = (
            f"Sessão: {state.get('session_id')} | Rota: {prior_trace} | "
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
            },
            ctx=runtime.tool_ctx,
        )
        new_tools = existing_tools + [handoff_res]
        handoff_id = handoff_res.get("data", {}).get("handoff_id") if handoff_res.get("ok") else None

        prior_response = (state.get("final_response") or "").strip()
        escalation_notice = (
            f"Registro de encaminhamento interno: #{handoff_id} (prioridade {priority}). "
            "Todo o contexto da sua conversa foi preservado para a equipe responsável."
            if handoff_id is not None
            else (
                "Encaminhei sua solicitação para nossa equipe responsável, "
                "preservando o contexto da conversa."
            )
        )

        final_reply = (
            f"{prior_response}\n\n{escalation_notice}" if prior_response else escalation_notice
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
