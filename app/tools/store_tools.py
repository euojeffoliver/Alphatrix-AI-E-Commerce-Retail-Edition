"""O que os agentes de atendimento conseguem fazer na loja: vitrine, carrinho, reserva, troca, entrega e vagas."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from langchain_core.tools import StructuredTool

from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.services import cart_service, catalog_service, operations_service, stock_list_service
from app.services.public_address_service import public_base_url
from app.tools import schemas
from app.tools.toolbox import Toolbox

if TYPE_CHECKING:
    from app.tools.registry import ToolContext

PICKUP_NEEDS_ACCOUNT = "Para reservar e pagar na loja, o cliente precisa entrar na conta ou fazer o cadastro no site"


def _require_known_person(ctx: ToolContext, fulfillment: str) -> None:
    """No site qualquer um digita um numero: sem conta, daria para prender o estoque por dias sem pagar."""
    if fulfillment == "pickup" and ctx.whatsapp_phone is None and ctx.user is None:
        raise DomainValidationError(PICKUP_NEEDS_ACCOUNT)


def _product_from_list(ctx: ToolContext, name: str) -> int:
    """O item da lista em PDF vira um produto fora da vitrine, para ter reserva, saldo e link como os outros."""
    item = stock_list_service.item_named(ctx.db, ctx.rag_service.vector_store_manager, name) if name else None
    if item is None:
        raise ResourceNotFoundError("Produto não encontrado.")
    product_id = stock_list_service.product_for(ctx.db, item).id
    # Gravado antes: se faltar saldo, a reserva desfaz a transacao inteira
    ctx.db.commit()
    return product_id


def _with_full_link(ctx: ToolContext, reservation: dict[str, Any]) -> dict[str, Any]:
    """No WhatsApp o link precisa do endereco inteiro da loja; no chat do site, o caminho basta."""
    if reservation.get("payment_url") and ctx.whatsapp_phone and ctx.settings is not None:
        base_url = public_base_url(ctx.db, ctx.settings)
        # Sem endereco publico o link nao abriria no celular
        reservation["payment_url"] = f"{base_url}{reservation['payment_url']}" if base_url else None
    return reservation


def _for_conversation(ctx: ToolContext, product: dict[str, Any]) -> dict[str, Any]:
    """Com estoque, a encomenda nem aparece para a IA. Sem estoque, vai junto o link para encomendar."""
    if not product.pop("on_request", False) or not product["available_on_request"]:
        return {key: value for key, value in product.items() if key not in {"available_on_request", "on_request_days"}}
    link: str | None = f"/produto/{product['slug']}?encomendar=1"
    if ctx.whatsapp_phone and ctx.settings is not None:
        base_url = public_base_url(ctx.db, ctx.settings)
        link = f"{base_url}{link}" if base_url else None
    return {**product, "on_request_link": link}


def _as_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError as exc:
        raise ValueError(f"Invalid date '{raw}'. Use YYYY-MM-DD format.") from exc


def _as_datetime(raw: str) -> datetime:
    try:
        return datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"Invalid datetime '{raw}'. Use ISO-8601 format like 2026-12-15T14:00:00Z.") from exc


def build_store_tools(ctx: ToolContext) -> list[StructuredTool]:
    """Monta as ferramentas ja presas ao cliente deste turno.

    A IA escolhe o produto, a data e a quantidade, mas nunca escolhe o cliente: conta,
    carrinho e numero do WhatsApp vem sempre do contexto, e nao do que ela escreveu.
    """
    box = Toolbox()
    user_id = ctx.user.id if ctx.user else None

    # Vitrine e estoque

    @box.tool(
        "search_products",
        schemas.SearchProductsInput,
        "Search the ALPHATRIX product catalog by keyword, category, stock, or price.",
    )
    def search_products(max_price: float | None, **filters: Any) -> dict[str, Any]:
        price = Decimal(str(max_price)) if max_price is not None else None
        found = catalog_service.search_products(ctx.db, max_price=price, **filters).model_dump(mode="json")
        return {**found, "items": [_for_conversation(ctx, item) for item in found["items"]]}

    @box.tool(
        "get_product_details",
        schemas.GetProductDetailsInput,
        "Retrieve detailed specifications, price, and live stock for a product by ID, SKU, or slug.",
    )
    def get_product_details(identifier: str) -> dict[str, Any]:
        return _for_conversation(ctx, catalog_service.get_product_by_identifier(ctx.db, identifier).model_dump(mode="json"))

    @box.tool(
        "check_inventory",
        schemas.CheckInventoryInput,
        "Check authoritative real-time operational stock in SQLite/PostgreSQL for a product ID.",
    )
    def check_inventory(product_id: int) -> dict[str, Any]:
        stock = catalog_service.get_product_inventory(ctx.db, product_id)
        return {"product_id": product_id, **stock.model_dump(mode="json")}

    @box.tool(
        "recommend_products",
        schemas.RecommendProductsInput,
        "Recommend in-stock products using upsell, downsell (strictly max 2 alternatives), or complementary strategy.",
    )
    def recommend_products(**wanted: Any) -> dict[str, Any]:
        return operations_service.recommend_products_logic(ctx.db, **wanted)

    # Carrinho

    def _customer_cart() -> Any:
        cart = cart_service.get_or_create_active_cart(ctx.db, cart_token=ctx.cart_token, user=ctx.user)
        ctx.cart_token = cart.session_token
        return cart

    @box.tool(
        "add_to_cart",
        schemas.AddToCartInput,
        "Add a validated quantity of an in-stock product to the customer's shopping cart.",
    )
    def add_to_cart(product_id: int, quantity: int) -> dict[str, Any]:
        cart = cart_service.add_item_to_cart(
            ctx.db, cart=_customer_cart(), product_id=product_id, quantity=quantity
        )
        return cart_service.serialize_cart(cart).model_dump(mode="json")

    @box.tool(
        "get_cart",
        schemas.GetCartInput,
        "Inspect items, quantities, shipping fee, and totals in the customer's active shopping cart.",
    )
    def get_cart(include_items: bool) -> dict[str, Any]:
        return cart_service.serialize_cart(_customer_cart()).model_dump(mode="json")

    # Reserva

    @box.tool(
        "create_reservation",
        schemas.CreateReservationInput,
        "Reserve an available product. 'pickup': the customer collects and pays at the store within some days, "
        "no link. 'delivery': the customer pays on the website within minutes and receives it at home.",
    )
    def create_reservation(
        fulfillment: str, customer_phone: str | None, product_id: int | None, list_item: str | None, **details: Any
    ) -> dict[str, Any]:
        _require_known_person(ctx, fulfillment)
        if product_id is None:
            product_id = _product_from_list(ctx, list_item or "")
        # Retirada pelo WhatsApp fica no numero de quem escreveu, para onde vai o lembrete
        writer = ctx.whatsapp_phone if fulfillment == "pickup" else None
        reservation = operations_service.create_reservation_logic(
            ctx.db,
            product_id=product_id,
            fulfillment=fulfillment,
            customer_id=ctx.customer_id,
            user_id=user_id,
            session_id=ctx.session_id,
            customer_phone=writer or customer_phone,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
            **details,
        )
        return _with_full_link(ctx, reservation)

    @box.tool(
        "change_reservation",
        schemas.ChangeReservationInput,
        "Switch an unpaid reservation between store pickup and home delivery, keeping the same product and code.",
    )
    def change_reservation(reservation_code: str, fulfillment: str) -> dict[str, Any]:
        _require_known_person(ctx, fulfillment)
        reservation = operations_service.change_reservation(
            ctx.db,
            reservation_code=reservation_code,
            fulfillment=fulfillment,
            user=ctx.user,
            session_id=ctx.session_id,
            sender_phone=ctx.whatsapp_phone,
            settings=ctx.settings,
            wuzapi_transport=ctx.wuzapi_transport,
        )
        return _with_full_link(ctx, reservation)

    @box.tool(
        "check_reservation",
        schemas.CheckReservationInput,
        "Consult an existing avulso product reservation status, remaining payment timer, and stock status by "
        "RES- code or phone.",
    )
    def check_reservation(reservation_code: str | None, customer_phone: str | None) -> dict[str, Any]:
        # Nome e telefone saem mascarados para quem nao e o dono da reserva nem da equipe
        reservation = operations_service.lookup_reservation_logic(
            ctx.db,
            reservation_code=reservation_code,
            customer_phone=customer_phone,
            mask_pii=True,
            requesting_user=ctx.user,
            sender_phone=ctx.sender_phone_e164,
            session_id=ctx.session_id,
        )
        return _with_full_link(ctx, reservation)

    # Troca

    @box.tool(
        "verify_exchange_order",
        schemas.VerifyExchangeOrderInput,
        "Verify whether an order number, buyer details, and product correspond to a real completed purchase "
        "before allowing an exchange.",
    )
    def verify_exchange_order(**purchase: Any) -> dict[str, Any]:
        return operations_service.verify_purchase_for_exchange_logic(ctx.db, user_id=user_id, **purchase)

    @box.tool(
        "register_exchange_request",
        schemas.RegisterExchangeRequestInput,
        "Register a product exchange/defect request and mark it for human review.",
    )
    def register_exchange_request(**request: Any) -> dict[str, Any]:
        return operations_service.register_exchange_request_logic(
            ctx.db,
            customer_id=ctx.customer_id,
            user_id=user_id,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
            **request,
        )

    # Agenda de entrega e recebimento

    @box.tool(
        "check_delivery_schedule",
        schemas.CheckDeliveryScheduleInput,
        "Check available and occupied 2-hour receiving/delivery slots for a date (YYYY-MM-DD).",
    )
    def check_delivery_schedule(target_date: str) -> dict[str, Any]:
        return operations_service.check_delivery_schedule_logic(
            ctx.db, target_date=_as_date(target_date), google_transport=ctx.google_transport
        )

    @box.tool(
        "schedule_delivery",
        schemas.ScheduleDeliveryInput,
        "Schedule a supplier receiving or delivery slot enforcing exclusive 2-hour non-overlapping windows "
        "(08:00-18:00).",
    )
    def schedule_delivery(scheduled_start: str, **details: Any) -> dict[str, Any]:
        return operations_service.schedule_delivery_logic(
            ctx.db,
            scheduled_start=_as_datetime(scheduled_start),
            customer_id=ctx.customer_id,
            requesting_user=ctx.user,
            google_transport=ctx.google_transport,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
            **details,
        )

    @box.tool(
        "reschedule_delivery",
        schemas.RescheduleDeliveryInput,
        "Reschedule an existing receiving/delivery to a new non-conflicting 2-hour slot.",
    )
    def reschedule_delivery(delivery_id: int, new_scheduled_start: str, notes: str | None) -> dict[str, Any]:
        return operations_service.reschedule_delivery_logic(
            ctx.db,
            delivery_id=delivery_id,
            new_scheduled_start=_as_datetime(new_scheduled_start),
            notes=notes,
            requesting_user=ctx.user,
            requesting_customer_id=ctx.customer_id,
            google_transport=ctx.google_transport,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
        )

    # PDFs da loja, vagas e atendente

    @box.tool(
        "search_knowledge_base",
        schemas.SearchKnowledgeBaseInput,
        "Search the FAISS vector store for uploaded PDF catalogs, product lists, manuals, and store policies.",
    )
    def search_knowledge_base(**search: Any) -> dict[str, Any]:
        found = ctx.rag_service.semantic_search(**search).model_dump(mode="json")
        for passage in found["results"]:
            # O que ja foi reservado por aqui o PDF nao sabe
            passage["excerpt"] = stock_list_service.update_units(
                ctx.db, passage["excerpt"], passage.get("document_id") or 0
            )
        return found

    @box.tool(
        "search_stock_list",
        schemas.SearchStockListInput,
        "Itens da lista de estoque em PDF que combinam com o pedido, com preco e saldo.",
    )
    def search_stock_list(query: str, exact: bool) -> dict[str, Any]:
        manager = ctx.rag_service.vector_store_manager
        if exact:
            item = stock_list_service.item_named(ctx.db, manager, query)
            items, words = [item] if item else [], []
        else:
            items, words = stock_list_service.find_items(ctx.db, manager, query)
        return {
            "words": words,
            "items": [
                {
                    "sku": item.sku,
                    "name": item.shown_name,
                    "list_item": item.name,
                    "price": f"{item.price:.2f}" if item.price is not None else None,
                    "units": max(0, item.units),
                }
                for item in items
            ],
        }

    @box.tool(
        "register_candidate",
        schemas.RegisterCandidateInput,
        "Register a pre-interviewed recruitment candidate (name, contact, and work experience) in the talent "
        "bank for HR.",
    )
    def register_candidate(**candidate: Any) -> dict[str, Any]:
        return operations_service.register_candidate_logic(ctx.db, **candidate)

    @box.tool(
        "create_human_handoff",
        schemas.CreateHumanHandoffInput,
        "Escalate the conversation to human staff preserving full conversational context.",
    )
    def create_human_handoff(**request: Any) -> dict[str, Any]:
        return operations_service.create_human_handoff_logic(
            ctx.db,
            conversation_id=ctx.conversation_id,
            customer_id=ctx.customer_id,
            wuzapi_transport=ctx.wuzapi_transport,
            settings=ctx.settings,
            **request,
        )

    return box.tools
