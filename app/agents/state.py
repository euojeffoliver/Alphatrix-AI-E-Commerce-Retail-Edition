"""Estado compartilhado (`AgentState`) e dependencias de execucao do grafo LangGraph."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel

from app.tools.registry import ToolContext


class AgentState(TypedDict, total=False):
    """O que passa de uma etapa para a outra do grafo durante uma mensagem."""

    session_id: str
    channel: str
    customer_id: int | None
    user_id: int | None
    cart_token: str | None
    is_verified_manager: bool

    # Memoria da conversa e a mensagem que acabou de chegar
    messages: list[dict[str, Any]]
    working_memory: dict[str, Any]
    current_message: str
    modality: str
    media_context: dict[str, Any]

    # Falta perguntar o nome; `new_name`: ele acabou de dizer
    needs_name: bool
    new_name: str

    # O que o orquestrador entendeu e por onde a conversa passou
    intent: str
    confidence: float
    assigned_agent: str
    agent_trace: list[str]
    extracted_entities: dict[str, Any]

    # O que as ferramentas e os PDFs devolveram
    tool_results: list[dict[str, Any]]
    rag_context: list[dict[str, Any]]

    # Passagem para o atendente, limite de voltas e resposta final
    execution_status: str
    requires_human_handoff: bool
    handoff_reason: str | None
    handoff_priority: str
    handoff_id: int | None
    handoff_message: str | None
    iteration_count: int
    max_iterations: int
    error_message: str | None
    final_response: str
    # Duvida respondida no meio de um formulario; o agente so acrescenta o que falta
    side_answer: str


@dataclass
class AgentRuntime:
    """Banco, ferramentas e modelos do turno. Ficam fora do estado porque nao podem ser serializados."""

    tool_ctx: ToolContext
    llm: BaseChatModel | None = None
    strict_llm: bool = False
    model_name: str | None = None
    # Agentes com modelo proprio: nome -> (modelo pronto, nome do modelo)
    agent_llms: dict[str, tuple[BaseChatModel, str]] = field(default_factory=dict)

    def for_agent(self, name: str) -> AgentRuntime:
        """Mesmo turno e mesmas ferramentas, com o modelo escolhido para este agente."""
        own = self.agent_llms.get(name)
        return replace(self, llm=own[0], model_name=own[1]) if own else self
