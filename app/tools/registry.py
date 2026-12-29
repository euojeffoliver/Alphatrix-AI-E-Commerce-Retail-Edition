"""Registro de ferramentas (Tool Calling) controladas pelo backend com permissao por agente."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from langchain_core.tools import StructuredTool
from sqlalchemy.orm import Session

from app.core.turn_trace import step
from app.database.models import User
from app.tools.catalog_manager_tools import (
    CATALOG_MANAGER_TOOL_NAMES,
    build_catalog_manager_tools,
)
from app.tools.store_tools import build_store_tools

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.rag.rag_service import RagService

# Permissao minima de ferramentas por departamento (o LLM nao executa nada fora da lista)
AGENT_TOOL_PERMISSIONS: dict[str, tuple[str, ...]] = {
    "sales": (
        "search_products",
        "get_product_details",
        "check_inventory",
        "recommend_products",
        "add_to_cart",
        "get_cart",
        "create_reservation",
        "change_reservation",
        "check_reservation",
        "search_knowledge_base",
        "search_stock_list",
        "create_human_handoff",
    ),
    "product": (
        "search_products",
        "get_product_details",
        "check_inventory",
        "recommend_products",
        "search_knowledge_base",
        "search_stock_list",
    ),
    "inventory": (
        "search_products",
        "get_product_details",
        "check_inventory",
        "search_knowledge_base",
        "search_stock_list",
    ),
    "receiving_schedule": (
        "check_delivery_schedule",
        "schedule_delivery",
        "reschedule_delivery",
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "exchange": (
        "get_product_details",
        "search_products",
        "verify_exchange_order",
        "register_exchange_request",
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "recruitment": (
        "register_candidate",
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "operation_info": (
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "human_handoff": (
        "create_human_handoff",
    ),
    "catalog_manager": CATALOG_MANAGER_TOOL_NAMES,
}

# So o codigo do agente chama. A IA nem enxerga: ela ja disse "reserva feita" sem ter reservado
CODE_ONLY_TOOL_NAMES: frozenset[str] = frozenset({"create_reservation", "search_stock_list"})

READ_ONLY_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "search_products",
        "get_product_details",
        "check_inventory",
        "recommend_products",
        "search_knowledge_base",
        "search_stock_list",
    }
)

# So consultam. Podem gravar uma limpeza (reserva vencida), mas repetir depois de uma queda nao faz mal
_LOOKUP_TOOL_NAMES: frozenset[str] = READ_ONLY_TOOL_NAMES | {"get_cart", "check_reservation", "check_delivery_schedule"}

MANDATORY_TOOL_NAMES: tuple[str, ...] = (
    "search_products",
    "get_product_details",
    "check_inventory",
    "recommend_products",
    "add_to_cart",
    "get_cart",
    "create_reservation",
    "change_reservation",
    "check_reservation",
    "check_delivery_schedule",
    "schedule_delivery",
    "reschedule_delivery",
    "register_exchange_request",
    "search_knowledge_base",
    "register_candidate",
    "create_human_handoff",
)


@dataclass
class ToolContext:
    """Quem esta conversando e com qual banco. Toda ferramenta do turno recebe este contexto."""

    db: Session
    rag_service: RagService
    session_id: str
    cart_token: str | None = None
    user: User | None = None
    customer_id: int | None = None
    conversation_id: int | None = None
    google_transport: Any = None
    wuzapi_transport: Any = None
    settings: Any = None
    storage: Any = None
    channel: str = "web_whatsapp_sim"
    sender_phone_e164: str | None = None
    verified_manager: Any = None
    media_bytes: bytes | None = None
    media_mime_type: str | None = None
    media_filename: str | None = None
    vision_provider: Any = None
    copy_provider: Any = None
    image_provider: Any = None
    whatsapp_sender: Any = None
    # Texto da loja no lugar do "Jeito de atender" do .md de cada agente. None: usa o publicado
    agent_guidance: dict[str, str] | None = None
    # Tom e prompt da resposta deste turno. None: usa o que o gerente publicou
    reply_style: str | None = None
    # Jeitos de atender deste turno. None: usa os publicados no painel
    service_skills: list[Any] | None = None
    opened_skills: list[Any] = field(default_factory=list)
    # So consulta: teste no painel e duvida no meio de um formulario. Nada e gravado
    read_only: bool = False
    # Chamado antes de uma ferramenta que faz algo: a mensagem do cliente e gravada junto com a acao
    before_action: Callable[[], None] | None = None

    @property
    def whatsapp_phone(self) -> str | None:
        """O numero de quem escreveu, so quando a mensagem veio mesmo do WhatsApp."""
        return self.sender_phone_e164 if self.channel.startswith("whatsapp") else None


def build_all_tools(ctx: ToolContext) -> dict[str, StructuredTool]:
    """Todas as ferramentas do sistema. Quem pode usar cada uma e decidido em `_allowed_tools`."""
    return {tool.name: tool for tool in (*build_store_tools(ctx), *build_catalog_manager_tools(ctx))}


def _allowed_tools(agent_name: str, ctx: ToolContext) -> tuple[str, ...]:
    allowed = AGENT_TOOL_PERMISSIONS.get(agent_name, ())
    if getattr(ctx, "read_only", False):
        return tuple(name for name in allowed if name in READ_ONLY_TOOL_NAMES)
    return allowed


def get_tools_for_agent(agent_name: str, ctx: ToolContext) -> list[StructuredTool]:
    """So as ferramentas que a IA deste agente pode pedir. O resto ela nem enxerga."""
    all_tools = build_all_tools(ctx)
    allowed_names = [name for name in _allowed_tools(agent_name, ctx) if name not in CODE_ONLY_TOOL_NAMES]
    return [all_tools[name] for name in allowed_names if name in all_tools]


def execute_authorized_tool(
    *,
    agent_name: str,
    tool_name: str,
    tool_args: dict[str, Any],
    ctx: ToolContext,
) -> dict[str, Any]:
    """Executa a ferramenta com a permissao do agente e anota a etapa no passo a passo da mensagem."""
    acts = tool_name not in _LOOKUP_TOOL_NAMES and ctx.before_action is not None
    with step("tool", tool_name) as entry:
        if acts:
            ctx.before_action()
        result = _execute_tool(agent_name=agent_name, tool_name=tool_name, tool_args=tool_args, ctx=ctx)
        if not result.get("ok"):
            entry["error"] = str(result.get("error_code") or "TOOL_ERROR")[:80]
            if tool_name not in READ_ONLY_TOOL_NAMES:
                # Recusou depois de travar ou mexer no banco: solta tudo antes de a IA responder
                ctx.db.rollback()
        elif acts:
            # A ferramenta pode ter desfeito a marca no meio do caminho e dado certo na segunda tentativa
            ctx.before_action()
            ctx.db.commit()
    return result


def _execute_tool(
    *,
    agent_name: str,
    tool_name: str,
    tool_args: dict[str, Any],
    ctx: ToolContext,
) -> dict[str, Any]:
    """Confere a permissao de novo e so entao executa: a IA pode pedir uma ferramenta que nao e dela."""
    allowed = _allowed_tools(agent_name, ctx)
    if tool_name not in allowed:
        logger.warning(
            "Blocked unauthorized tool call: agent='%s' attempted tool='%s'",
            agent_name,
            tool_name,
        )
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": "TOOL_PERMISSION_DENIED",
            "error": f"Agent '{agent_name}' is not authorized to execute '{tool_name}'.",
        }

    # Mexer no catalogo pelo WhatsApp: so gestor com numero confirmado e permissao
    if agent_name == "catalog_manager" or tool_name in CATALOG_MANAGER_TOOL_NAMES:
        mgr = getattr(ctx, "verified_manager", None)
        is_allowed = (
            getattr(mgr, "can_approve_publish", False)
            if tool_name == "publish_product"
            else getattr(mgr, "can_manage_catalog", False)
        )
        if mgr is None or not is_allowed:
            logger.warning(
                "Blocked unverified manager tool call: channel='%s' tool='%s'",
                ctx.channel,
                tool_name,
            )
            return {
                "ok": False,
                "tool": tool_name,
                "error_code": "MANAGER_VERIFICATION_REQUIRED",
                "error": "Operação permitida apenas para gestores com WhatsApp verificado e permissão RBAC.",
            }

    all_tools = build_all_tools(ctx)
    tool = all_tools.get(tool_name)
    if tool is None:
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": "UNKNOWN_TOOL",
            "error": f"Unknown tool '{tool_name}'.",
        }

    try:
        raw_output = tool.invoke(tool_args)
        parsed: dict[str, Any] = json.loads(raw_output) if isinstance(raw_output, str) else raw_output
        return parsed
    except Exception as exc:
        logger.info("Tool '%s' argument validation failed: %s", tool_name, exc)
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": "INVALID_TOOL_ARGUMENTS",
            "error": str(exc),
        }
