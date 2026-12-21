"""Estado compartilhado (`AgentState`) e dependencias de execucao do grafo LangGraph."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict

from langchain_core.language_models import BaseChatModel

from app.tools.registry import ToolContext


class AgentState(TypedDict, total=False):
    """Shared multi-agent state flowing across all LangGraph nodes and transitions."""

    session_id: str
    channel: str
    customer_id: int | None
    user_id: int | None
    cart_token: str | None
    is_verified_manager: bool

    # Conversational memory and current turn input
    messages: list[dict[str, Any]]
    working_memory: dict[str, Any]
    current_message: str
    modality: str
    media_context: dict[str, Any]

    # Orchestrator classification and routing trace
    intent: str
    confidence: float
    assigned_agent: str
    agent_trace: list[str]
    extracted_entities: dict[str, Any]

    # Tool calling and RAG artifacts
    tool_results: list[dict[str, Any]]
    rag_context: list[dict[str, Any]]

    # Execution control, Human-in-the-Loop, and output
    execution_status: str
    requires_human_handoff: bool
    handoff_reason: str | None
    handoff_priority: str
    handoff_id: int | None
    iteration_count: int
    max_iterations: int
    error_message: str | None
    final_response: str


@dataclass
class AgentRuntime:
    """Non-serializable runtime handles injected into LangGraph nodes via closures."""

    tool_ctx: ToolContext
    llm: BaseChatModel | None = None
    strict_llm: bool = False
    model_name: str | None = None
