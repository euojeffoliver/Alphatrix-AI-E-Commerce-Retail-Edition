"""Agente CatalogManager para gestores verificados via WhatsApp (sem SQL direto)."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.agents.base import (
    extract_sku,
    next_trace,
    run_llm_tool_loop,
)
from app.agents.state import AgentRuntime, AgentState
from app.core.channels.approval_handler import handle_whatsapp_approval_command
from app.tools.registry import execute_authorized_tool

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "Você é o Gestor de Catálogo Inteligente (WhatsApp Manager) da ALPHATRIX Retail Edition.\n"
    "Atende exclusivamente gestores verificados no backend (UserChannelBinding + RBAC).\n"
    "REGRAS INVIOLÁVEIS:\n"
    "1. Execute toda operação de catálogo APENAS pelas ferramentas autorizadas (nunca escreva SQL).\n"
    "2. Novos produtos nascem sempre em DRAFT. Alterações invalidam aprovações pendentes.\n"
    "3. NUNCA invente ou modifique preço/estoque por conta própria: use estritamente o valor informado pelo gestor.\n"
    "4. Publicação no site exige submissão de prévia e aprovação explícita via código no WhatsApp.\n"
    "5. Responda de forma objetiva, organizada linha a linha e em português do Brasil."
)

_PRICE_UPDATE_RE = re.compile(
    r"(?:preco|preço|valor)\s+(?:do\s+|da\s+)?(?P<sku>[A-Z0-9-]{3,32})\s+(?:para\s+)?R?\$?\s*(?P<val>\d+(?:[.,]\d{1,2})?)",
    re.IGNORECASE,
)
_STOCK_UPDATE_RE = re.compile(
    r"(?:estoque|saldo|quantidade)\s+(?:do\s+|da\s+)?(?P<sku>[A-Z0-9-]{3,32})\s+(?:para\s+)?(?P<qty>\d+)\b",
    re.IGNORECASE,
)


def _deterministic_manager_fallback(
    message: str,
    runtime: AgentRuntime,
    *,
    has_media: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Despacha comandos objetivos do gestor quando LLM nao esta injetado (modo offline)."""
    lower = (message or "").lower().strip()
    tool_results: list[dict[str, Any]] = []

    price_m = _PRICE_UPDATE_RE.search(message)
    if price_m:
        sku = price_m.group("sku").upper()
        val = float(price_m.group("val").replace(",", "."))
        res = execute_authorized_tool(
            agent_name="catalog_manager",
            tool_name="update_price",
            tool_args={"product_identifier": sku, "price": val},
            ctx=runtime.tool_ctx,
        )
        tool_results.append(res)
        if res.get("ok"):
            return (
                f"Preço oficial do item {sku} atualizado para R$ {val:.2f}. "
                "Nova versão em DRAFT criada; envie para aprovação antes de publicar."
            ), tool_results
        return f"Não foi possível atualizar o preço: {res.get('error')}", tool_results

    stock_m = _STOCK_UPDATE_RE.search(message)
    if stock_m:
        sku = stock_m.group("sku").upper()
        qty = int(stock_m.group("qty"))
        res = execute_authorized_tool(
            agent_name="catalog_manager",
            tool_name="update_inventory",
            tool_args={"product_identifier": sku, "quantity_available": qty},
            ctx=runtime.tool_ctx,
        )
        tool_results.append(res)
        if res.get("ok"):
            return (
                f"Estoque oficial de {sku} atualizado para {qty} unidades em DRAFT."
            ), tool_results
        return f"Não foi possível atualizar o estoque: {res.get('error')}", tool_results

    if any(k in lower for k in ("listar", "lista de produtos", "ver catalogo", "ver catálogo")):
        res = execute_authorized_tool(
            agent_name="catalog_manager",
            tool_name="list_products",
            tool_args={"limit": 10},
            ctx=runtime.tool_ctx,
        )
        tool_results.append(res)
        if res.get("ok"):
            items = res["data"].get("items") or []
            lines = [f"Catálogo ({res['data'].get('total', 0)} itens):"]
            for it in items[:8]:
                lines.append(
                    f"- {it['sku']} | {it['name']} | R$ {it['price']} | Estoque {it['inventory']['sellable_quantity']} | {it.get('workflow_status', 'PUBLISHED')}"
                )
            return "\n".join(lines), tool_results
        return str(res.get("error")), tool_results

    if any(k in lower for k in ("gerar imagem", "foto studio", "nano banana", "previa", "prévia")):
        sku = extract_sku(message) or ""
        if sku:
            res = execute_authorized_tool(
                agent_name="catalog_manager",
                tool_name="generate_product_image",
                tool_args={"product_identifier": sku},
                ctx=runtime.tool_ctx,
            )
            tool_results.append(res)
            if res.get("ok"):
                data = res["data"]
                return (
                    f"Prévia comercial gerada para {data.get('sku', sku)} (v{data.get('version_number')}). "
                    f"Preço oficial preservado: R$ {data.get('official_price')}. "
                    f"Confirme via WhatsApp com código {data.get('code_hint')}."
                ), tool_results
            return f"Falha ao gerar prévia: {res.get('error')}", tool_results

    if has_media and any(k in lower for k in ("cadastrar", "novo produto", "adicionar")):
        return (
            "Recebi a foto do produto. Informe nome, SKU, preço oficial e estoque para salvar em DRAFT."
        ), tool_results

    if any(k in lower for k in ("buscar ", "consultar estoque", "procurar ")):
        query = re.sub(r"^(?:buscar|procurar|consultar estoque)\s+", "", message, flags=re.I).strip()
        res = execute_authorized_tool(
            agent_name="catalog_manager",
            tool_name="search_inventory",
            tool_args={"query": query, "limit": 8},
            ctx=runtime.tool_ctx,
        )
        tool_results.append(res)
        if res.get("ok"):
            items = res["data"].get("items") or []
            return f"Busca no catálogo retornou {len(items)} item(ns).", tool_results

    return (
        "Painel WhatsApp Manager autenticado. Comandos disponíveis: "
        "listar produtos | buscar <termo> | preco <SKU> <valor> | estoque <SKU> <qtd> | "
        "gerar imagem <SKU> | APROVAR APR-XXXXXX | REJEITAR APR-XXXXXX motivo"
    ), tool_results


def make_catalog_manager_node(runtime: AgentRuntime):
    """Cria o no LangGraph exclusivo para gestores autenticados no WhatsApp."""

    def catalog_manager_node(state: AgentState) -> dict[str, Any]:
        verified_mgr = getattr(runtime.tool_ctx, "verified_manager", None)
        if not state.get("is_verified_manager") or verified_mgr is None:
            return {
                "assigned_agent": "catalog_manager",
                "agent_trace": next_trace(state, "catalog_manager"),
                "execution_status": "completed",
                "final_response": (
                    "Acesso restrito: operações administrativas de catálogo via WhatsApp exigem "
                    "número verificado e autorização no painel da loja."
                ),
            }

        message = state.get("current_message", "")
        approval_outcome = handle_whatsapp_approval_command(
            runtime.tool_ctx.db,
            text=message,
            manager=verified_mgr,
        )
        if approval_outcome is not None:
            tool_record = {
                "ok": bool(approval_outcome.get("ok")),
                "tool": "publish_product",
                "data": approval_outcome.get("data") or {},
            }
            return {
                "assigned_agent": "catalog_manager",
                "agent_trace": next_trace(state, "catalog_manager"),
                "tool_results": [*state.get("tool_results", []), tool_record],
                "execution_status": "completed",
                "final_response": str(approval_outcome.get("reply") or ""),
            }

        if runtime.llm is not None:
            llm_out = run_llm_tool_loop(
                agent_name="catalog_manager",
                system_prompt=_SYSTEM_PROMPT,
                state=state,
                runtime=runtime,
                max_tool_rounds=4,
            )
            if llm_out is not None:
                text, tool_results, rag_sources = llm_out
                return {
                    "assigned_agent": "catalog_manager",
                    "agent_trace": next_trace(state, "catalog_manager"),
                    "tool_results": [*state.get("tool_results", []), *tool_results],
                    "rag_context": [*state.get("rag_context", []), *rag_sources],
                    "execution_status": "completed",
                    "final_response": text,
                }

        has_media = bool(getattr(runtime.tool_ctx, "media_bytes", None))
        text, tool_results = _deterministic_manager_fallback(message, runtime, has_media=has_media)
        return {
            "assigned_agent": "catalog_manager",
            "agent_trace": next_trace(state, "catalog_manager"),
            "tool_results": [*state.get("tool_results", []), *tool_results],
            "execution_status": "completed",
            "final_response": text,
        }

    return catalog_manager_node
