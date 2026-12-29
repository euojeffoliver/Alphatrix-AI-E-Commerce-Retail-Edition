"""Duvida no meio do formulario: trocas, recebimento e vagas consultam a loja e voltam ao que falta.

Estes agentes seguem passos em codigo e a conversa fica presa a eles ate o fim. Aqui a IA so consulta, com as
ferramentas de leitura, e a resposta passa pelo conferente. Quem registra continua sendo o codigo de cada agente.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import logging
import re
from typing import Any, Final

from app.agents.answer_check import check_answer
from app.agents.base import run_llm_tool_loop
from app.agents.fact_check import has_question
from app.agents.knowledge_gap import GAP_MARKER
from app.agents.operation_info_agent import store_facts
from app.agents.state import AgentRuntime, AgentState

logger = logging.getLogger(__name__)

FORM_AGENTS: Final[dict[str, str]] = {
    "exchange": "um pedido de troca",
    "receiving_schedule": "um agendamento de entrega de mercadoria",
    "recruitment": "um cadastro para vaga de emprego",
}
NO_QUESTION: Final = "SEM_PERGUNTA"
NOT_FOUND: Final = "Não tenho essa informação aqui. Se quiser falar com um atendente, é só pedir."
_PRODUCT_LOOKUPS: Final = frozenset({"search_products", "get_product_details"})
_MAX_CHARS: Final = 500
_PROMPT: Final = (
    "Você tira dúvidas do cliente de uma loja enquanto ele preenche {form}. Outra parte do sistema cuida do "
    "formulário; você só responde a dúvida.\n"
    "Olhe APENAS a última mensagem do cliente:\n"
    f"- Se ela só informa dados, confirma algo ou pergunta quais dados faltam, responda exatamente {NO_QUESTION}.\n"
    "- Se ela pergunta algo sobre a loja, as regras dela ou um produto, responda em até 2 frases, só com o que está "
    "nos DADOS DA LOJA ou no resultado das ferramentas.\n"
    "- O que não estiver nos DADOS DA LOJA, procure antes com search_knowledge_base.\n"
    f"- Se não encontrar, responda exatamente {GAP_MARKER}. Nunca complete com o que as lojas costumam fazer.\n"
    "- Não peça dados, não diga que registrou, agendou ou enviou nada, e não prometa retorno.\n\n"
    "DADOS DA LOJA:\n{facts}"
)

AgentNode = Callable[[AgentState], dict[str, Any]]


def with_side_question(name: str, node: AgentNode, runtime: AgentRuntime) -> AgentNode:
    """O agente recebe a duvida ja respondida e so acrescenta o que falta no formulario."""

    def run(state: AgentState) -> dict[str, Any]:
        found = _answer(name, state, runtime)
        if found is None:
            return node(state)
        text, tools, sources = found
        result = node({**state, "side_answer": text, "tool_results": [*(state.get("tool_results") or []), *tools]})
        return {**result, "rag_context": [*(state.get("rag_context") or []), *sources]}

    return run


def _answer(
    name: str, state: AgentState, runtime: AgentRuntime
) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]] | None:
    if runtime.llm is None or not has_question(state.get("current_message", "")):
        return None
    # So leitura: mesmo que o modelo peca, o registro de ferramentas recusa cadastrar, agendar ou chamar alguem
    reader = replace(runtime, strict_llm=False, tool_ctx=replace(runtime.tool_ctx, read_only=True))
    try:
        found = run_llm_tool_loop(
            agent_name=name,
            system_prompt=_PROMPT.format(form=FORM_AGENTS[name], facts="\n".join(f"- {fact}" for fact in store_facts(reader))),
            state=state,
            runtime=reader,
            max_tool_rounds=2,
        )
        if found is None or not found[0] or NO_QUESTION in found[0]:
            return None
        text, tools, sources = found
        about_product = any(item.get("tool") in _PRODUCT_LOOKUPS for item in tools)
        checked = check_answer(
            {"final_response": text, "tool_results": [*(state.get("tool_results") or []), *tools]},
            state=state, runtime=reader, agent="product" if about_product else "operation_info",
        )["final_response"]
    except Exception as exc:
        # Sem conferencia a resposta nao sai. O formulario continua, que e o que ja acontecia
        logger.warning("Duvida no formulario ficou sem resposta: %s", type(exc).__name__)
        return None
    if GAP_MARKER in checked:
        checked = NOT_FOUND
    return re.sub(r"\n{2,}", "\n", checked)[:_MAX_CHARS].strip(), tools, sources
