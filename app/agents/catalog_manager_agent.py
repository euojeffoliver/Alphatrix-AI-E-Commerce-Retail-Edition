"""Agente CatalogManager para gestores verificados via WhatsApp (sem SQL direto)."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import extract_sku
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of
from app.core.channels.approval_handler import handle_whatsapp_approval_command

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


def make_catalog_manager_node(runtime: AgentRuntime):
    """Cria o no exclusivo do gestor com numero confirmado: aprovacao, IA com ferramentas e comandos."""

    def catalog_manager_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("catalog_manager", state, runtime)
        manager = getattr(runtime.tool_ctx, "verified_manager", None)
        if not state.get("is_verified_manager") or manager is None:
            return turn.reply(
                "Acesso restrito: operações administrativas de catálogo via WhatsApp exigem "
                "número verificado e autorização no painel da loja."
            )
        approval = handle_whatsapp_approval_command(runtime.tool_ctx.db, text=turn.message, manager=manager)
        if approval is not None:
            turn.tools.append(
                {"ok": bool(approval.get("ok")), "tool": "publish_product", "data": approval.get("data") or {}}
            )
            return turn.reply(str(approval.get("reply") or ""))
        text = turn.think(_SYSTEM_PROMPT) if runtime.llm is not None else None
        return turn.reply(text if text is not None else _run_command(turn))

    return catalog_manager_node


def _run_command(turn: AgentTurn) -> str:
    """Sem IA, o gestor usa comandos curtos."""
    lower = turn.message.lower()
    if said := _PRICE_UPDATE_RE.search(turn.message):
        return _change_price(turn, said.group("sku").upper(), float(said.group("val").replace(",", ".")))
    if said := _STOCK_UPDATE_RE.search(turn.message):
        return _change_stock(turn, said.group("sku").upper(), int(said.group("qty")))
    if any(word in lower for word in ("listar", "lista de produtos", "ver catalogo", "ver catálogo")):
        return _list_products(turn)
    if any(word in lower for word in ("gerar imagem", "foto studio", "nano banana", "previa", "prévia")):
        if sku := extract_sku(turn.message):
            return _make_preview(turn, sku)
    has_photo = bool(getattr(turn.runtime.tool_ctx, "media_bytes", None))
    if has_photo and any(word in lower for word in ("cadastrar", "novo produto", "adicionar")):
        return "Recebi a foto do produto. Informe nome, SKU, preço oficial e estoque para salvar em DRAFT."
    if any(word in lower for word in ("buscar ", "consultar estoque", "procurar ")):
        query = re.sub(r"^(?:buscar|procurar|consultar estoque)\s+", "", turn.message, flags=re.IGNORECASE).strip()
        found = turn.use("search_inventory", query=query, limit=8)
        if found.get("ok"):
            return f"Busca no catálogo retornou {len(items_of(found) or [])} item(ns)."
    return (
        "Painel WhatsApp Manager autenticado. Comandos disponíveis: "
        "listar produtos | buscar <termo> | preco <SKU> <valor> | estoque <SKU> <qtd> | "
        "gerar imagem <SKU> | APROVAR APR-XXXXXX | REJEITAR APR-XXXXXX motivo"
    )


def _change_price(turn: AgentTurn, sku: str, price: float) -> str:
    changed = turn.use("update_price", product_identifier=sku, price=price)
    if not changed.get("ok"):
        return f"Não foi possível atualizar o preço: {changed.get('error')}"
    return (
        f"Preço oficial do item {sku} atualizado para R$ {price:.2f}. "
        "Nova versão em DRAFT criada; envie para aprovação antes de publicar."
    )


def _change_stock(turn: AgentTurn, sku: str, quantity: int) -> str:
    changed = turn.use("update_inventory", product_identifier=sku, quantity_available=quantity)
    if not changed.get("ok"):
        return f"Não foi possível atualizar o estoque: {changed.get('error')}"
    return f"Estoque oficial de {sku} atualizado para {quantity} unidades em DRAFT."


def _list_products(turn: AgentTurn) -> str:
    found = turn.use("list_products", limit=10)
    if not found.get("ok"):
        return str(found.get("error"))
    lines = [
        f"- {item['sku']} | {item['name']} | R$ {item['price']} "
        f"| Estoque {item['inventory']['sellable_quantity']} | {item.get('workflow_status', 'PUBLISHED')}"
        for item in (items_of(found) or [])[:8]
    ]
    return "\n".join([f"Catálogo ({found['data'].get('total', 0)} itens):", *lines])


def _make_preview(turn: AgentTurn, sku: str) -> str:
    made = turn.use("generate_product_image", product_identifier=sku)
    if not made.get("ok"):
        return f"Falha ao gerar prévia: {made.get('error')}"
    data = made["data"]
    return (
        f"Prévia comercial gerada para {data.get('sku', sku)} (v{data.get('version_number')}). "
        f"Preço oficial preservado: R$ {data.get('official_price')}. "
        f"Confirme via WhatsApp com código {data.get('code_hint')}."
    )
