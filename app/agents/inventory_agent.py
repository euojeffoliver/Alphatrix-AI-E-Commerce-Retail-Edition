"""Agente de estoque: consulta disponibilidade real no SQL e regras/catalogo no FAISS."""

from __future__ import annotations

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

INVENTORY_SYSTEM_PROMPT = (
    "Você é o atendente responsável por disponibilidade e estoque da loja AKITEM.\n"
    "Como atender:\n"
    "1. Consulte primeiro search_products / check_inventory para itens da vitrine online.\n"
    "2. Consulte também search_knowledge_base(query=..., k=6) para localizar produtos do catálogo completo da loja.\n"
    "3. Responda de forma curta, limpa, sem emojis e sem markdown informando: Nome do Produto, Especificações, "
    "Preço e Estoque disponível.\n"
    "4. Não mencione termos técnicos como banco SQL, FAISS, RAG ou nomes de arquivos PDF."
)


def make_inventory_node(runtime: AgentRuntime):
    """Create the Inventory Agent LangGraph node."""

    def inventory_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        existing_rag = list(state.get("rag_context") or [])

        llm_result = run_llm_tool_loop(
            agent_name="inventory",
            system_prompt=INVENTORY_SYSTEM_PROMPT,
            state=state,
            runtime=runtime,
        )
        if llm_result is not None:
            reply, new_tools, new_rag = llm_result
            return {
                "assigned_agent": "inventory",
                "agent_trace": next_trace(state, "inventory"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "rag_context": existing_rag + new_rag,
                "final_response": reply,
                "execution_status": "completed",
            }

        message = state.get("current_message", "")
        new_tools: list[dict[str, Any]] = []
        new_rag: list[dict[str, Any]] = []

        # 1. Authoritative operational inventory query (SQLite/PostgreSQL)
        sku = extract_sku(message)
        term = sku or extract_product_search_term(message)
        stock_lines: list[str] = []

        if sku:
            prod_res = execute_authorized_tool(
                agent_name="inventory",
                tool_name="get_product_details",
                tool_args={"identifier": sku},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(prod_res)
            if prod_res.get("ok"):
                prod = prod_res["data"]
                inv_res = execute_authorized_tool(
                    agent_name="inventory",
                    tool_name="check_inventory",
                    tool_args={"product_id": prod["id"]},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(inv_res)
                inv = inv_res.get("data", {})
                status_txt = "Disponível" if inv.get("is_in_stock") else "Indisponível"
                stock_lines.append(
                    f"- **{prod['name']}** (`{prod['sku']}`): {status_txt} — "
                    f"{inv.get('sellable_quantity', 0)} un. vendáveis "
                    f"(físico: {inv.get('quantity_available', 0)}, reservado: {inv.get('quantity_reserved', 0)}, "
                    f"local: {inv.get('warehouse_location', 'Matriz')})."
                )
        elif term:
            search_res = execute_authorized_tool(
                agent_name="inventory",
                tool_name="search_products",
                tool_args={"query": term, "limit": 5},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(search_res)
            for prod in search_res.get("data", {}).get("items", []):
                inv_res = execute_authorized_tool(
                    agent_name="inventory",
                    tool_name="check_inventory",
                    tool_args={"product_id": prod["id"]},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(inv_res)
                inv = inv_res.get("data", {})
                status_txt = "Disponível" if inv.get("is_in_stock") else "Indisponível"
                stock_lines.append(
                    f"- **{prod['name']}** (`{prod['sku']}`): {status_txt} — "
                    f"{inv.get('sellable_quantity', 0)} un. vendáveis."
                )

        # 2. Documentary RAG semantic search (FAISS)
        kb_res = execute_authorized_tool(
            agent_name="inventory",
            tool_name="search_knowledge_base",
            tool_args={"query": message, "k": 3},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(kb_res)
        rag_hits = kb_res.get("data", {}).get("results", []) if kb_res.get("ok") else []
        new_rag.extend(rag_hits)

        parts: list[str] = []
        if stock_lines:
            parts.append(
                "**Consulta ao Estoque Operacional (fonte oficial SQL):**\n"
                + "\n".join(stock_lines)
            )
        if rag_hits:
            doc_lines = [
                f"- [{hit.get('original_filename') or hit.get('filename')}, p. {hit.get('page')}]: "
                f"{str(hit.get('excerpt', ''))[:220]}"
                for hit in rag_hits
            ]
            parts.append("**Informações Documentais Recuperadas (FAISS RAG):**\n" + "\n".join(doc_lines))

        if not parts:
            reply = (
                "Não encontrei registros específicos no estoque operacional nem documentos "
                "indexados para essa consulta. Informe o nome ou SKU do produto para checar a disponibilidade."
            )
        else:
            reply = "\n\n".join(parts)

        return {
            "assigned_agent": "inventory",
            "agent_trace": next_trace(state, "inventory"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "rag_context": existing_rag + new_rag,
            "final_response": reply,
            "execution_status": "completed",
        }

    return inventory_node
