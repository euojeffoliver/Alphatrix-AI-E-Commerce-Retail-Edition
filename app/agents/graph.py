"""Grafo LangGraph que orquestra o roteamento entre os agentes especializados e o escalonamento humano."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.agents.catalog_manager_agent import make_catalog_manager_node
from app.agents.communication_agent import make_communication_node
from app.agents.delivery_agent import make_delivery_node
from app.agents.exchange_agent import make_exchange_node
from app.agents.human_handoff import make_human_handoff_node
from app.agents.institutional_agent import make_institutional_node
from app.agents.inventory_agent import make_inventory_node
from app.agents.orchestrator import make_orchestrator_node, route_from_orchestrator
from app.agents.product_agent import make_product_node
from app.agents.recruitment_agent import make_recruitment_node
from app.agents.sales_agent import make_sales_node
from app.agents.state import AgentRuntime, AgentState

SPECIALIST_NODE_NAMES: tuple[str, ...] = (
    "sales",
    "product",
    "inventory",
    "delivery",
    "exchange",
    "recruitment",
    "communication",
    "institutional",
    "catalog_manager",
)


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
    """Monta e compila o grafo de atendimento multiagente.

    Fluxo:
        START -> orchestrator -> [agente especialista | human_handoff] -> [human_handoff | END]
    """
    workflow = StateGraph(AgentState)

    # Registra o orquestrador, os 8 agentes de departamento e o no de escalonamento humano
    workflow.add_node("orchestrator", make_orchestrator_node(runtime))
    workflow.add_node("sales", make_sales_node(runtime))
    workflow.add_node("product", make_product_node(runtime))
    workflow.add_node("inventory", make_inventory_node(runtime))
    workflow.add_node("delivery", make_delivery_node(runtime))
    workflow.add_node("exchange", make_exchange_node(runtime))
    workflow.add_node("recruitment", make_recruitment_node(runtime))
    workflow.add_node("communication", make_communication_node(runtime))
    workflow.add_node("institutional", make_institutional_node(runtime))
    workflow.add_node("catalog_manager", make_catalog_manager_node(runtime))
    workflow.add_node("human_handoff", make_human_handoff_node(runtime))

    workflow.add_edge(START, "orchestrator")

    workflow.add_conditional_edges(
        "orchestrator",
        route_from_orchestrator,
        {
            "sales": "sales",
            "product": "product",
            "inventory": "inventory",
            "delivery": "delivery",
            "exchange": "exchange",
            "recruitment": "recruitment",
            "communication": "communication",
            "institutional": "institutional",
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
