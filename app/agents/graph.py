"""Liga o orquestrador, os oito agentes e a passagem para o atendente em um grafo do LangGraph."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.answer_check import AI_CHECKED_AGENTS, check_answer
from app.agents.catalog_manager_agent import make_catalog_manager_node
from app.agents.receiving_schedule_agent import make_receiving_schedule_node
from app.agents.customer_name import ask_name, greet, must_ask
from app.agents.exchange_agent import make_exchange_node
from app.agents.human_handoff import make_human_handoff_node
from app.agents.operation_info_agent import make_operation_info_node
from app.agents.inventory_agent import make_inventory_node
from app.agents.knowledge_gap import KNOWLEDGE_AGENTS, resolve_knowledge_gap
from app.agents.orchestrator import make_orchestrator_node, route_from_orchestrator
from app.agents.product_agent import make_product_node
from app.agents.product_answer import answer_from_stock, no_fake_reservation, tidy, with_request_link
from app.agents.recruitment_agent import make_recruitment_node
from app.agents.sales_agent import make_sales_node
from app.agents.side_question import FORM_AGENTS, with_side_question
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn
from app.core.turn_trace import step
from app.services.ai_usage_service import usage_scope

AgentNode = Callable[[AgentState], dict[str, Any]]

SPECIALIST_NODE_NAMES: tuple[str, ...] = (
    "sales",
    "product",
    "inventory",
    "receiving_schedule",
    "exchange",
    "recruitment",
    "operation_info",
    "catalog_manager",
)


def _specialist(name: str, node: AgentNode, runtime: AgentRuntime) -> AgentNode:
    """Mede o uso do agente e passa a resposta pelo conferente antes de ela seguir para o cliente."""
    if name in FORM_AGENTS:
        node = with_side_question(name, node, runtime.for_agent(name))

    def run(state: AgentState) -> dict[str, Any]:
        if name in KNOWLEDGE_AGENTS and must_ask(state):
            return ask_name(AgentTurn(name, state, runtime))
        with usage_scope(agent=name), step("agent", name):
            result = node(state)
        # Trocas, recebimento e vagas ja sairam conferidos por regra em codigo (fact_check)
        if name not in AI_CHECKED_AGENTS:
            return result
        if name in KNOWLEDGE_AGENTS or name == "operation_info":
            result = no_fake_reservation(result, agent=name, state=state)
        result = check_answer(result, state=state, runtime=runtime, agent=name)
        result = answer_from_stock(result, agent=name, state=state, runtime=runtime)
        result = tidy(resolve_knowledge_gap(result, state=state, runtime=runtime), agent=name)
        result = with_request_link(result, agent=name, state=state)
        return {**result, "final_response": greet(str(result.get("final_response") or ""), state)}

    return run


def route_after_specialist(state: AgentState) -> str:
    """Decide se encerra o turno ou encaminha para atendimento humano (com limite de iteracoes)."""
    if state.get("requires_human_handoff"):
        return "human_handoff"
    iteration = int(state.get("iteration_count", 0))
    max_iter = int(state.get("max_iterations", 6))
    if iteration >= max_iter and not state.get("final_response"):
        return "human_handoff"
    return END


def build_multi_agent_graph(
    runtime: AgentRuntime,
    *,
    checkpointer: MemorySaver | None = None,
) -> Any:
    """Monta o caminho da conversa entre os agentes.

        inicio -> orquestrador -> um dos oito agentes (ou o atendente humano) -> fim

    O orquestrador escolhe um por mensagem, e o agente escolhido ainda pode chamar o atendente.
    """
    workflow = StateGraph(AgentState)

    # O orquestrador, os oito agentes e a passagem para o atendente
    workflow.add_node("orchestrator", _specialist("orchestrator", make_orchestrator_node(runtime.for_agent("orchestrator")), runtime))
    workflow.add_node("sales", _specialist("sales", make_sales_node(runtime.for_agent("sales")), runtime))
    workflow.add_node("product", _specialist("product", make_product_node(runtime.for_agent("product")), runtime))
    workflow.add_node("inventory", _specialist("inventory", make_inventory_node(runtime.for_agent("inventory")), runtime))
    workflow.add_node("receiving_schedule", _specialist("receiving_schedule", make_receiving_schedule_node(runtime.for_agent("receiving_schedule")), runtime))
    workflow.add_node("exchange", _specialist("exchange", make_exchange_node(runtime.for_agent("exchange")), runtime))
    workflow.add_node("recruitment", _specialist("recruitment", make_recruitment_node(runtime.for_agent("recruitment")), runtime))
    workflow.add_node("operation_info", _specialist("operation_info", make_operation_info_node(runtime.for_agent("operation_info")), runtime))
    workflow.add_node("catalog_manager", _specialist("catalog_manager", make_catalog_manager_node(runtime.for_agent("catalog_manager")), runtime))
    workflow.add_node("human_handoff", _specialist("human_handoff", make_human_handoff_node(runtime), runtime))

    workflow.add_edge(START, "orchestrator")

    workflow.add_conditional_edges(
        "orchestrator",
        route_from_orchestrator,
        {
            "sales": "sales",
            "product": "product",
            "inventory": "inventory",
            "receiving_schedule": "receiving_schedule",
            "exchange": "exchange",
            "recruitment": "recruitment",
            "operation_info": "operation_info",
            "catalog_manager": "catalog_manager",
            "human_handoff": "human_handoff",
        },
    )

    for specialist in SPECIALIST_NODE_NAMES:
        workflow.add_conditional_edges(
            specialist,
            route_after_specialist,
            {
                "human_handoff": "human_handoff",
                END: END,
            },
        )

    workflow.add_edge("human_handoff", END)

    return workflow.compile(checkpointer=checkpointer)
