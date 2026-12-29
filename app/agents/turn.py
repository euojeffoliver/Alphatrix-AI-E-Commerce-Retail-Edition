"""Um turno de um agente: a mensagem, a memoria da conversa, as ferramentas usadas e a resposta para o grafo."""

from __future__ import annotations

from typing import Any

from app.agents.base import agent_prompt, bump_iteration, humanize_agent_reply, next_trace, run_llm_tool_loop
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool


class AgentTurn:
    def __init__(self, agent: str, state: AgentState, runtime: AgentRuntime) -> None:
        self.agent = agent
        self.state = state
        self.runtime = runtime
        self.message: str = state.get("current_message", "").strip()
        self.intent: str = state.get("intent", "")
        self.memory: dict[str, Any] = (state.get("working_memory") or {}).get("recent_entities") or {}
        self.tools: list[dict[str, Any]] = []
        self.sources: list[dict[str, Any]] = []

    def use(self, tool: str, **args: Any) -> dict[str, Any]:
        """Chama a ferramenta com a permissao deste agente e guarda o resultado."""
        result = execute_authorized_tool(
            agent_name=self.agent, tool_name=tool, tool_args=args, ctx=self.runtime.tool_ctx
        )
        self.tools.append(result)
        return result

    def think(self, prompt: str | None = None) -> str | None:
        """A IA responde escolhendo as ferramentas. None: nao ha IA, e o agente segue pelas regras."""
        found = run_llm_tool_loop(
            agent_name=self.agent,
            system_prompt=prompt or agent_prompt(self.agent, self.runtime),
            state=self.state,
            runtime=self.runtime,
        )
        if found is None:
            return None
        text, tools, sources = found
        self.tools += tools
        self.sources += sources
        return text

    def write(self, instruction: str, facts: str, *, required: list[str] | None = None) -> str:
        """A IA reescreve com naturalidade os fatos que o codigo ja decidiu."""
        return humanize_agent_reply(
            agent_name=self.agent,
            role_instruction=instruction,
            state=self.state,
            runtime=self.runtime,
            fallback_reply=facts,
            required_tokens=required,
        )

    def remember(self, **changes: Any) -> dict[str, Any]:
        """O que a conversa passa a saber depois deste turno."""
        return {**(self.state.get("extracted_entities") or {}), **changes}

    def reply(self, text: str, **extra: Any) -> dict[str, Any]:
        return {
            "assigned_agent": self.agent,
            "agent_trace": next_trace(self.state, self.agent),
            "iteration_count": bump_iteration(self.state),
            "tool_results": [*(self.state.get("tool_results") or []), *self.tools],
            "rag_context": [*(self.state.get("rag_context") or []), *self.sources],
            "cart_token": self.runtime.tool_ctx.cart_token,
            "final_response": text,
            "execution_status": "completed",
            **extra,
        }


def items_of(result: dict[str, Any], key: str = "items") -> list[dict[str, Any]]:
    """A lista que a ferramenta achou; vazia se ela falhou."""
    return result["data"].get(key, []) if result.get("ok") else []
