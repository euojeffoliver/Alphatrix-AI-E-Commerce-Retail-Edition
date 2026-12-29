"""Quando o catalogo nao tem a resposta: chama o atendente ou, se a loja ligou, pesquisa na internet."""

from __future__ import annotations

import re
from typing import Any, Final

from app.agents.state import AgentRuntime, AgentState
from app.services import reply_style
from app.services.web_search_service import is_store_only_topic, search_product

KNOWLEDGE_AGENTS: Final[frozenset[str]] = frozenset({"sales", "product", "inventory"})
GAP_MARKER: Final = "SEM_INFORMACAO"
KNOWLEDGE_GAP_RULE: Final = (
    "QUANDO A LOJA NÃO TEM A INFORMAÇÃO:\n"
    "- Consulte antes as ferramentas de produto e de documentos.\n"
    "- Se o cliente perguntar algo sobre um produto (característica, diferença, uso, composição) e nenhum "
    f"resultado trouxer a resposta, responda SOMENTE com uma linha: {GAP_MARKER}: <nome do produto e a pergunta>.\n"
    "- Nunca complete com o que você acha que sabe, mesmo que pareça óbvio, como dizer que papel sulfite é "
    "branco. Se a cor não está nos resultados, a loja não tem essa informação.\n"
    "- Se a mensagem tiver mais de uma pergunta e faltar a resposta de uma delas, use essa linha mesmo assim, "
    "sem pular a pergunta.\n"
    "- Não use essa linha para saudação, compra, pedido ou "
    "quando faltar o cliente dizer qual é o produto.\n\n"
)
# Antes de dizer que nao sabe, o agente precisa ter olhado nos dois lugares
REQUIRED_LOOKUPS: Final[dict[str, str]] = {
    "search_products": "o catálogo (search_products)",
    "search_knowledge_base": "os documentos (search_knowledge_base)",
}
_MARKER_RE = re.compile(rf"{GAP_MARKER}\s*:?\s*(.*)", re.IGNORECASE | re.DOTALL)
_ASK_HUMAN = "Não tenho essa informação aqui. Vou chamar um atendente para te ajudar."
_ONLY_SITE_CHANNELS = ("web",)


def resolve_knowledge_gap(
    result: dict[str, Any], *, state: AgentState, runtime: AgentRuntime
) -> dict[str, Any]:
    """Troca o marcador interno por uma resposta com fonte ou pelo atendimento humano."""
    match = _MARKER_RE.search(str(result.get("final_response") or ""))
    if match is None:
        return result
    message = state.get("current_message", "")
    question = " ".join(match.group(1).split()) or message
    ctx = runtime.tool_ctx
    about_store = result.get("assigned_agent") == "operation_info"
    # O cliente pode ter perguntado preco ou garantia e o modelo resumido sem dizer isso
    can_search = (
        ctx.settings is not None
        # Horario e politica so a loja sabe: a internet nao responde por ela
        and not about_store
        and str(state.get("channel") or "").startswith(_ONLY_SITE_CHANNELS)
        and not is_store_only_topic(message)
    )
    if can_search:
        answer = search_product(
            ctx.db, ctx.settings, question=question, tone=reply_style.prompt_block(reply_style.saved(ctx.db))
        )
        if answer.outcome == "answered":
            entities = {
                **(result.get("extracted_entities") or {}),
                "ui_widget": "web_sources",
                "widget_data": {
                    "sources": answer.sources,
                    "suggestions_html": answer.suggestions_html,
                },
            }
            return {
                **result,
                "final_response": answer.text,
                "extracted_entities": entities,
                "execution_status": "completed",
            }
    return {
        **result,
        "final_response": "",
        "requires_human_handoff": True,
        "handoff_reason": f"Pergunta sem resposta {'nas informações da loja' if about_store else 'no catálogo'}: {question[:200]}",
        "handoff_priority": "medium",
        "handoff_message": _ASK_HUMAN,
    }


def apply_store_name(text: str, store_name: str) -> str:
    """Troca o nome da plataforma pelo da loja nos textos prontos e nas respostas da IA."""
    clean = store_name.strip()
    if not clean or clean == "ALPHATRIX":
        return text
    return re.sub(r"ALPHATRIX(?: AI Commerce)?", lambda _m: clean, text)
