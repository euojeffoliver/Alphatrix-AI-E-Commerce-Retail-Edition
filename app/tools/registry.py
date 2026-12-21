"""Registro de ferramentas (Tool Calling) controladas pelo backend com permissao por agente."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from langchain_core.tools import StructuredTool
from sqlalchemy.orm import Session

from app.database.models import User
from app.exceptions import AlphatrixBaseError
from app.services import cart_service, catalog_service, operations_service
from app.tools.catalog_manager_tools import (
    CATALOG_MANAGER_TOOL_NAMES,
    build_catalog_manager_tools,
)
from app.tools.schemas import (
    AddToCartInput,
    CheckDeliveryScheduleInput,
    CheckInventoryInput,
    CheckReservationInput,
    CreateHumanHandoffInput,
    CreateReservationInput,
    GetCartInput,
    GetProductDetailsInput,
    PrepareCampaignInput,
    RecommendProductsInput,
    RegisterCandidateInput,
    RegisterExchangeRequestInput,
    RescheduleDeliveryInput,
    ScheduleDeliveryInput,
    SearchKnowledgeBaseInput,
    SearchProductsInput,
    VerifyExchangeOrderInput,
)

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
        "check_reservation",
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "product": (
        "search_products",
        "get_product_details",
        "check_inventory",
        "recommend_products",
        "search_knowledge_base",
    ),
    "inventory": (
        "search_products",
        "get_product_details",
        "check_inventory",
        "search_knowledge_base",
    ),
    "delivery": (
        "check_delivery_schedule",
        "schedule_delivery",
        "reschedule_delivery",
        "create_human_handoff",
    ),
    "exchange": (
        "get_product_details",
        "search_products",
        "verify_exchange_order",
        "register_exchange_request",
        "create_human_handoff",
    ),
    "recruitment": (
        "register_candidate",
        "create_human_handoff",
    ),
    "communication": (
        "search_products",
        "prepare_campaign",
        "search_knowledge_base",
    ),
    "institutional": (
        "search_knowledge_base",
        "create_human_handoff",
    ),
    "human_handoff": (
        "create_human_handoff",
    ),
    "catalog_manager": CATALOG_MANAGER_TOOL_NAMES,
}

MANDATORY_TOOL_NAMES: tuple[str, ...] = (
    "search_products",
    "get_product_details",
    "check_inventory",
    "recommend_products",
    "add_to_cart",
    "get_cart",
    "create_reservation",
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
    """Scoped runtime context injected into backend tools during a conversation turn."""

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


def _parse_iso_date(raw: str) -> date:
    cleaned = raw.strip()
    try:
        return date.fromisoformat(cleaned[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid date '{raw}'. Use YYYY-MM-DD format.") from exc


def _parse_iso_datetime(raw: str) -> datetime:
    cleaned = raw.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid datetime '{raw}'. Use ISO-8601 format like 2026-12-15T14:00:00Z."
        ) from exc


def _safe_tool_call(tool_name: str, fn: Any, **kwargs: Any) -> dict[str, Any]:
    """Run a backend tool safely and convert domain errors into structured payloads."""
    try:
        data = fn(**kwargs)
        return {"ok": True, "tool": tool_name, "data": data}
    except AlphatrixBaseError as exc:
        logger.info("Tool %s rejected by business rule: %s", tool_name, exc.message)
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": exc.code,
            "error": exc.message,
            "details": exc.details,
        }
    except ValueError as exc:
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": "INVALID_ARGUMENTS",
            "error": str(exc),
        }
    except Exception as exc:
        logger.exception("Unexpected error executing tool %s", tool_name)
        return {
            "ok": False,
            "tool": tool_name,
            "error_code": "TOOL_EXECUTION_ERROR",
            "error": "Unable to complete the requested operation safely.",
        }


def build_all_tools(ctx: ToolContext) -> dict[str, StructuredTool]:
    """Build all validated LangChain StructuredTools bound to the current ToolContext."""

    def _search_products(
        query: str | None = None,
        category_slug: str | None = None,
        in_stock_only: bool = False,
        max_price: float | None = None,
        limit: int = 8,
    ) -> str:
        result = _safe_tool_call(
            "search_products",
            lambda: catalog_service.search_products(
                ctx.db,
                query=query,
                category_slug=category_slug,
                in_stock_only=in_stock_only,
                max_price=Decimal(str(max_price)) if max_price is not None else None,
                limit=limit,
            ).model_dump(mode="json"),
        )
        return json.dumps(result, ensure_ascii=False)

    def _get_product_details(identifier: str) -> str:
        result = _safe_tool_call(
            "get_product_details",
            lambda: catalog_service.get_product_by_identifier(ctx.db, identifier).model_dump(
                mode="json"
            ),
        )
        return json.dumps(result, ensure_ascii=False)

    def _check_inventory(product_id: int) -> str:
        result = _safe_tool_call(
            "check_inventory",
            lambda: {
                "product_id": product_id,
                **catalog_service.get_product_inventory(ctx.db, product_id).model_dump(
                    mode="json"
                ),
            },
        )
        return json.dumps(result, ensure_ascii=False)

    def _recommend_products(
        product_id: int | None = None,
        category_slug: str | None = None,
        strategy: str = "complementary",
        max_results: int = 2,
    ) -> str:
        result = _safe_tool_call(
            "recommend_products",
            operations_service.recommend_products_logic,
            db=ctx.db,
            product_id=product_id,
            category_slug=category_slug,
            strategy=strategy,
            max_results=max_results,
        )
        return json.dumps(result, ensure_ascii=False)

    def _add_to_cart(product_id: int, quantity: int = 1) -> str:
        def _exec() -> dict[str, Any]:
            cart = cart_service.get_or_create_active_cart(
                ctx.db, cart_token=ctx.cart_token, user=ctx.user
            )
            ctx.cart_token = cart.session_token
            updated = cart_service.add_item_to_cart(
                ctx.db, cart=cart, product_id=product_id, quantity=quantity
            )
            return cart_service.serialize_cart(updated).model_dump(mode="json")

        result = _safe_tool_call("add_to_cart", _exec)
        return json.dumps(result, ensure_ascii=False)

    def _get_cart(include_items: bool = True) -> str:
        def _exec() -> dict[str, Any]:
            cart = cart_service.get_or_create_active_cart(
                ctx.db, cart_token=ctx.cart_token, user=ctx.user
            )
            ctx.cart_token = cart.session_token
            return cart_service.serialize_cart(cart).model_dump(mode="json")

        result = _safe_tool_call("get_cart", _exec)
        return json.dumps(result, ensure_ascii=False)

    def _create_reservation(
        product_id: int,
        quantity: int = 1,
        customer_name: str | None = None,
        customer_phone: str | None = None,
        payment_method: str | None = None,
        notes: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "create_reservation",
            operations_service.create_reservation_logic,
            db=ctx.db,
            product_id=product_id,
            quantity=quantity,
            customer_id=ctx.customer_id,
            user_id=ctx.user.id if ctx.user else None,
            session_id=ctx.session_id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            payment_method=payment_method,
            notes=notes,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
        )
        return json.dumps(result, ensure_ascii=False)

    def _check_reservation(
        reservation_code: str | None = None,
        customer_phone: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "check_reservation",
            operations_service.lookup_reservation_logic,
            db=ctx.db,
            reservation_code=reservation_code,
            customer_phone=customer_phone,
        )
        return json.dumps(result, ensure_ascii=False)

    def _verify_exchange_order(
        order_number: str,
        customer_name: str | None = None,
        customer_phone: str | None = None,
        product_id: int | None = None,
        product_description: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "verify_exchange_order",
            operations_service.verify_purchase_for_exchange_logic,
            db=ctx.db,
            order_number=order_number,
            customer_name=customer_name,
            customer_phone=customer_phone,
            product_id=product_id,
            product_description=product_description,
            user_id=ctx.user.id if ctx.user else None,
        )
        return json.dumps(result, ensure_ascii=False)

    def _check_delivery_schedule(target_date: str) -> str:
        result = _safe_tool_call(
            "check_delivery_schedule",
            lambda: operations_service.check_delivery_schedule_logic(
                ctx.db,
                target_date=_parse_iso_date(target_date),
                google_transport=ctx.google_transport,
            ),
        )
        return json.dumps(result, ensure_ascii=False)

    def _schedule_delivery(
        scheduled_start: str,
        address: str | None = None,
        company_name: str | None = None,
        driver_name: str | None = None,
        item_quantity: str | None = None,
        supplier_email: str | None = None,
        order_id: int | None = None,
        notes: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "schedule_delivery",
            lambda: operations_service.schedule_delivery_logic(
                ctx.db,
                scheduled_start=_parse_iso_datetime(scheduled_start),
                address=address,
                company_name=company_name,
                driver_name=driver_name,
                item_quantity=item_quantity,
                supplier_email=supplier_email,
                order_id=order_id,
                customer_id=ctx.customer_id,
                notes=notes,
                google_transport=ctx.google_transport,
                wuzapi_transport=ctx.wuzapi_transport,
                settings=ctx.settings,
            ),
        )
        return json.dumps(result, ensure_ascii=False)

    def _reschedule_delivery(
        delivery_id: int, new_scheduled_start: str, notes: str | None = None
    ) -> str:
        result = _safe_tool_call(
            "reschedule_delivery",
            lambda: operations_service.reschedule_delivery_logic(
                ctx.db,
                delivery_id=delivery_id,
                new_scheduled_start=_parse_iso_datetime(new_scheduled_start),
                notes=notes,
                google_transport=ctx.google_transport,
                wuzapi_transport=ctx.wuzapi_transport,
                settings=ctx.settings,
            ),
        )
        return json.dumps(result, ensure_ascii=False)

    def _register_exchange_request(
        reason: str = "Solicitação de troca",
        defect_description: str = "Solicitação de troca para perícia presencial na loja",
        order_number: str | None = None,
        customer_name: str | None = None,
        customer_phone: str | None = None,
        payment_method: str | None = None,
        preferred_schedule: str | None = None,
        has_photo: bool = False,
        product_id: int | None = None,
        product_description: str | None = None,
        order_id: int | None = None,
        notes: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "register_exchange_request",
            operations_service.register_exchange_request_logic,
            db=ctx.db,
            reason=reason,
            defect_description=defect_description,
            order_number=order_number,
            customer_name=customer_name,
            customer_phone=customer_phone,
            payment_method=payment_method,
            preferred_schedule=preferred_schedule,
            has_photo=has_photo,
            product_id=product_id,
            product_description=product_description,
            order_id=order_id,
            customer_id=ctx.customer_id,
            user_id=ctx.user.id if ctx.user else None,
            notes=notes,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
        )
        return json.dumps(result, ensure_ascii=False)

    def _search_knowledge_base(
        query: str, k: int = 6, category: str | None = None
    ) -> str:
        result = _safe_tool_call(
            "search_knowledge_base",
            lambda: ctx.rag_service.semantic_search(
                query=query, k=k, category=category
            ).model_dump(mode="json"),
        )
        return json.dumps(result, ensure_ascii=False)

    def _register_candidate(
        full_name: str,
        email: str | None = None,
        position_applied: str = "Banco de Talentos ALPHATRIX",
        age: int | None = None,
        stock_or_sales_experience: str | None = None,
        phone: str | None = None,
        experience_summary: str | None = None,
        interview_answers: dict[str, Any] | None = None,
        disc_profile: str | None = None,
        enneagram_profile: str | None = None,
    ) -> str:
        result = _safe_tool_call(
            "register_candidate",
            operations_service.register_candidate_logic,
            db=ctx.db,
            full_name=full_name,
            email=email,
            position_applied=position_applied,
            age=age,
            stock_or_sales_experience=stock_or_sales_experience,
            phone=phone,
            experience_summary=experience_summary,
            interview_answers=interview_answers,
            disc_profile=disc_profile,
            enneagram_profile=enneagram_profile,
        )
        return json.dumps(result, ensure_ascii=False)

    def _create_human_handoff(
        reason: str,
        context_summary: str,
        priority: str = "medium",
        customer_phone: str | None = None,
        customer_name: str | None = None,
        last_message: str | None = None,
        channel: str | None = None,
        dispatch_whatsapp: bool = True,
    ) -> str:
        result = _safe_tool_call(
            "create_human_handoff",
            operations_service.create_human_handoff_logic,
            db=ctx.db,
            reason=reason,
            context_summary=context_summary,
            priority=priority,
            conversation_id=ctx.conversation_id,
            customer_id=ctx.customer_id,
            customer_phone=customer_phone,
            customer_name=customer_name,
            last_message=last_message,
            channel=channel,
            dispatch_whatsapp=dispatch_whatsapp,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
        )
        return json.dumps(result, ensure_ascii=False)

    def _prepare_campaign(
        title: str,
        season_or_event: str,
        message_template: str,
        target_segment: str = "all_customers",
    ) -> str:
        result = _safe_tool_call(
            "prepare_campaign",
            operations_service.prepare_campaign_logic,
            db=ctx.db,
            title=title,
            season_or_event=season_or_event,
            message_template=message_template,
            target_segment=target_segment,
        )
        return json.dumps(result, ensure_ascii=False)

    tools = [
        StructuredTool.from_function(
            func=_search_products,
            name="search_products",
            description="Search the ALPHATRIX product catalog by keyword, category, stock, or price.",
            args_schema=SearchProductsInput,
        ),
        StructuredTool.from_function(
            func=_get_product_details,
            name="get_product_details",
            description="Retrieve detailed specifications, price, and live stock for a product by ID, SKU, or slug.",
            args_schema=GetProductDetailsInput,
        ),
        StructuredTool.from_function(
            func=_check_inventory,
            name="check_inventory",
            description="Check authoritative real-time operational stock in SQLite/PostgreSQL for a product ID.",
            args_schema=CheckInventoryInput,
        ),
        StructuredTool.from_function(
            func=_recommend_products,
            name="recommend_products",
            description="Recommend in-stock products using upsell, downsell (strictly max 2 alternatives), or complementary strategy.",
            args_schema=RecommendProductsInput,
        ),
        StructuredTool.from_function(
            func=_add_to_cart,
            name="add_to_cart",
            description="Add a validated quantity of an in-stock product to the customer's shopping cart.",
            args_schema=AddToCartInput,
        ),
        StructuredTool.from_function(
            func=_get_cart,
            name="get_cart",
            description="Inspect items, quantities, shipping fee, and totals in the customer's active shopping cart.",
            args_schema=GetCartInput,
        ),
        StructuredTool.from_function(
            func=_create_reservation,
            name="create_reservation",
            description="Create a time-limited operational stock reservation (default configurable in /admin, 5 min) for an available product.",
            args_schema=CreateReservationInput,
        ),
        StructuredTool.from_function(
            func=_check_reservation,
            name="check_reservation",
            description="Consult an existing avulso product reservation status, remaining payment timer, and stock status by RES- code or phone.",
            args_schema=CheckReservationInput,
        ),
        StructuredTool.from_function(
            func=_verify_exchange_order,
            name="verify_exchange_order",
            description="Verify whether an order number, buyer details, and product correspond to a real completed purchase before allowing an exchange.",
            args_schema=VerifyExchangeOrderInput,
        ),
        StructuredTool.from_function(
            func=_check_delivery_schedule,
            name="check_delivery_schedule",
            description="Check available and occupied 2-hour receiving/delivery slots for a date (YYYY-MM-DD).",
            args_schema=CheckDeliveryScheduleInput,
        ),
        StructuredTool.from_function(
            func=_schedule_delivery,
            name="schedule_delivery",
            description="Schedule a supplier receiving or delivery slot enforcing exclusive 2-hour non-overlapping windows (08:00-18:00).",
            args_schema=ScheduleDeliveryInput,
        ),
        StructuredTool.from_function(
            func=_reschedule_delivery,
            name="reschedule_delivery",
            description="Reschedule an existing receiving/delivery to a new non-conflicting 2-hour slot.",
            args_schema=RescheduleDeliveryInput,
        ),
        StructuredTool.from_function(
            func=_register_exchange_request,
            name="register_exchange_request",
            description="Register a product exchange/defect request and mark it for human review.",
            args_schema=RegisterExchangeRequestInput,
        ),
        StructuredTool.from_function(
            func=_search_knowledge_base,
            name="search_knowledge_base",
            description="Search the FAISS vector store for uploaded PDF catalogs, product lists, manuals, policies, and Grupo Fidelidade info.",
            args_schema=SearchKnowledgeBaseInput,
        ),
        StructuredTool.from_function(
            func=_register_candidate,
            name="register_candidate",
            description="Register a pre-interviewed recruitment candidate with preliminary DISC and Enneagram references for HR.",
            args_schema=RegisterCandidateInput,
        ),
        StructuredTool.from_function(
            func=_create_human_handoff,
            name="create_human_handoff",
            description="Escalate the conversation to human staff preserving full conversational context.",
            args_schema=CreateHumanHandoffInput,
        ),
        StructuredTool.from_function(
            func=_prepare_campaign,
            name="prepare_campaign",
            description="Prepare and save a seasonal commercial campaign template in the database (no external dispatch).",
            args_schema=PrepareCampaignInput,
        ),
        *build_catalog_manager_tools(ctx, _safe_tool_call),
    ]
    return {t.name: t for t in tools}


def get_tools_for_agent(agent_name: str, ctx: ToolContext) -> list[StructuredTool]:
    """Return ONLY the tools explicitly authorized for `agent_name`."""
    all_tools = build_all_tools(ctx)
    allowed_names = AGENT_TOOL_PERMISSIONS.get(agent_name, ())
    return [all_tools[name] for name in allowed_names if name in all_tools]


def execute_authorized_tool(
    *,
    agent_name: str,
    tool_name: str,
    tool_args: dict[str, Any],
    ctx: ToolContext,
) -> dict[str, Any]:
    """Backend-enforced tool executor validating agent permissions before invocation."""
    allowed = AGENT_TOOL_PERMISSIONS.get(agent_name, ())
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

    # Protecao estrita: ferramentas de catalogo exijem vinculo WhatsApp verificado + RBAC no backend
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
