"""Agente de produtos: especificacoes tecnicas, comparacoes e identificacao por imagem."""

from __future__ import annotations

import json
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_product_search_term,
    extract_sku,
    next_trace,
    run_llm_tool_loop,
)
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool

PRODUCT_SYSTEM_PROMPT = (
    "Você é o especialista em produtos da loja AKITEM.\n"
    "Como atender:\n"
    "- Consulte search_products / get_product_details e, se precisar ou não achar na vitrine, "
    "consulte também search_knowledge_base(query=..., k=6).\n"
    "- Mostre os produtos de forma curta, limpa, sem emojis e sem markdown, com: Nome do Produto, Especificações e Preço.\n"
    "- Quando o cliente enviar foto ou pedir comparação, destaque os diferenciais em poucas linhas e "
    "indique opções parecidas via recommend_products."
)


def make_product_node(runtime: AgentRuntime):
    """Create the Product Agent LangGraph node."""

    def product_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        existing_rag = list(state.get("rag_context") or [])

        llm_result = run_llm_tool_loop(
            agent_name="product",
            system_prompt=PRODUCT_SYSTEM_PROMPT,
            state=state,
            runtime=runtime,
        )
        if llm_result is not None:
            reply, new_tools, new_rag = llm_result
            return {
                "assigned_agent": "product",
                "agent_trace": next_trace(state, "product"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "rag_context": existing_rag + new_rag,
                "final_response": reply,
                "execution_status": "completed",
            }

        message = state.get("current_message", "")
        media_ctx = state.get("media_context") or {}
        visual_keywords = media_ctx.get("detected_keywords") or media_ctx.get("product_query")
        search_term = (
            str(visual_keywords)
            if visual_keywords
            else (extract_sku(message) or extract_product_search_term(message))
        )

        new_tools: list[dict[str, Any]] = []
        search_res = execute_authorized_tool(
            agent_name="product",
            tool_name="search_products",
            tool_args={"query": search_term, "limit": 4},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(search_res)
        items = search_res.get("data", {}).get("items", []) if search_res.get("ok") else []

        if not items:
            # Broader listing so customer gets structured comparison options
            all_res = execute_authorized_tool(
                agent_name="product",
                tool_name="search_products",
                tool_args={"in_stock_only": True, "limit": 3},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(all_res)
            items = all_res.get("data", {}).get("items", []) if all_res.get("ok") else []

        lines: list[str] = []
        for p in items[:3]:
            specs = json.dumps(p.get("specifications", {}), ensure_ascii=False)
            lines.append(
                f"- **{p['name']}** (`{p['sku']}`) | Categoria: {p['category_name']} | "
                f"Preço: R$ {p['price']} | Estoque: {p['inventory']['sellable_quantity']} un.\n"
                f"  Especificações: {specs}"
            )

        similar_block = ""
        if items:
            rec_res = execute_authorized_tool(
                agent_name="product",
                tool_name="recommend_products",
                tool_args={
                    "product_id": items[0]["id"],
                    "strategy": "complementary",
                    "max_results": 2,
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(rec_res)
            recs = rec_res.get("data", {}).get("recommendations", [])
            if recs:
                similar_block = "\nProdutos relacionados / semelhantes: " + ", ".join(
                    f"{r['name']} (R$ {r['price']})" for r in recs
                )

        prefix = (
            "Com base na análise visual enviada, encontrei os produtos mais compatíveis:\n"
            if media_ctx
            else "Análise técnica e comparativo de produtos AKITEM:\n"
        )
        reply = prefix + "\n".join(lines) + similar_block
        return {
            "assigned_agent": "product",
            "agent_trace": next_trace(state, "product"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "final_response": reply,
            "execution_status": "completed",
        }

    return product_node
