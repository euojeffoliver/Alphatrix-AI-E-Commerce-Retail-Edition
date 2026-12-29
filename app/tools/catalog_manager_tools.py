"""Ferramentas que o gestor usa pelo WhatsApp. Todas conferem a permissao dele de novo."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.config import get_settings
from app.core.ai.product_copy import GeminiCommercialCopyProvider
from app.core.storage.factory import build_object_storage
from app.database.models import ApprovalRequest, Category, Product
from app.exceptions import AuthorizationError, ResourceNotFoundError
from app.multimodal.vision import GeminiVisionProvider, VisionAnalysisResult
from app.services import catalog_admin_service, store_config_service
from app.services.ai_product_pipeline import (
    dispatch_approval_preview_whatsapp,
    format_approval_preview_message,
    run_ai_product_pipeline,
)
from app.services.catalog_admin_service import _load_product_full
from app.services.hybrid_search_service import HybridSearchService
from app.services.security import verify_password
from app.themes.theme_service import apply_theme_preset
from app.tools.toolbox import Toolbox

if TYPE_CHECKING:
    from app.tools.registry import ToolContext


CATALOG_MANAGER_TOOL_NAMES: tuple[str, ...] = (
    "create_product",
    "update_product",
    "update_price",
    "generate_product_image",
    "generate_description",
    "list_products",
    "search_inventory",
    "update_inventory",
    "submit_for_approval",
    "publish_product",
    "remove_from_catalog",
    "update_banner",
)


class CreateProductToolInput(BaseModel):
    name: str = Field(..., min_length=2, max_length=200)
    sku: str = Field(..., min_length=2, max_length=64)
    price: float = Field(..., ge=0)
    description: str = Field(..., min_length=2, max_length=4000)
    quantity_available: int = Field(default=0, ge=0)
    category_id: int | None = None
    category_name: str | None = Field(default=None, max_length=120)
    attach_uploaded_image: bool = True


class UpdateProductToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU (e.g. '11' or 'AX-101')")
    name: str | None = Field(default=None, min_length=2, max_length=200)
    description: str | None = Field(default=None, min_length=2, max_length=4000)
    price: float | None = Field(default=None, ge=0)
    quantity_available: int | None = Field(default=None, ge=0)
    category_id: int | None = None


class UpdatePriceToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    price: float = Field(..., ge=0, description="New official BRL price supplied by manager")


class GenerateProductImageToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    style_hint: str = Field(default="clean_studio")
    instructions: str | None = Field(default=None, max_length=500)


class GenerateDescriptionToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    instructions: str | None = Field(default=None, max_length=500)


class ListProductsToolInput(BaseModel):
    status_filter: str | None = None
    search: str | None = None
    limit: int = Field(default=20, ge=1, le=50)


class SearchInventoryToolInput(BaseModel):
    query: str | None = None
    category_slug: str | None = None
    limit: int = Field(default=10, ge=1, le=30)


class UpdateInventoryToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    quantity_available: int = Field(..., ge=0)


class SubmitForApprovalToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    ttl_hours: int = Field(default=24, ge=1, le=168)


class PublishProductToolInput(BaseModel):
    approval_code: str = Field(..., min_length=4, max_length=64)
    approval_id: int | None = None


class RemoveFromCatalogToolInput(BaseModel):
    product_identifier: str = Field(..., description="Product ID or SKU")
    mode: str = Field(default="showcase", description="'showcase' or 'deactivate'")


class UpdateBannerToolInput(BaseModel):
    banner_title: str = Field(..., min_length=2, max_length=180)
    banner_subtitle: str | None = Field(default=None, max_length=240)
    banner_badge: str | None = Field(default=None, max_length=60)
    theme_slug: str | None = None


def _require_verified_manager(ctx: ToolContext, *, require_approve: bool = False) -> Any:
    mgr = ctx.verified_manager
    if mgr is None or not getattr(mgr, "can_manage_catalog", False):
        raise AuthorizationError(
            "Operação restrita a gestor com WhatsApp verificado (UserChannelBinding) e permissão catalog.write."
        )
    if require_approve and not getattr(mgr, "can_approve_publish", False):
        raise AuthorizationError(
            "Sua conta não possui permissão de publicação no WhatsApp (catalog.publish_whatsapp)."
        )
    return mgr


def _find_product_id(ctx: ToolContext, identifier: str) -> int:
    """O gestor escreve o numero, o SKU ou o endereco da pagina."""
    raw = str(identifier or "").strip()
    product = ctx.db.get(Product, int(raw)) if raw.isdigit() else None
    for column in (Product.sku, Product.slug):
        product = product or ctx.db.scalar(select(Product).where(column.ilike(raw)))
    if product is None:
        raise ResourceNotFoundError(f"Produto '{identifier}' não encontrado no catálogo.")
    return product.id


def _choose_category(ctx: ToolContext, name: str | None, user: Any) -> int:
    """A categoria pedida, criada se for nova. Sem pedido, a primeira da loja."""
    if name:
        query = select(Category).where(Category.name.ilike(name.strip()))
    else:
        query = select(Category).where(Category.is_active.is_(True)).order_by(Category.id.asc())
    category = ctx.db.scalar(query)
    if category is not None:
        return category.id
    created = catalog_admin_service.create_category(
        ctx.db, name=name.strip() if name else "Geral", actor_user=user
    )
    return int(created["id"])


def _find_approval_id(ctx: ToolContext, code: str) -> int:
    pending = ctx.db.scalars(
        select(ApprovalRequest)
        .where(ApprovalRequest.state == "PENDING_APPROVAL", ApprovalRequest.code_hint == code[:6] + "***")
        .order_by(ApprovalRequest.id.desc())
    ).all()
    for approval in pending:
        if verify_password(code, approval.approval_code_hash):
            return approval.id
    raise ResourceNotFoundError(
        f"Solicitação de aprovação para código '{code}' não encontrada ou já processada."
    )


def build_catalog_manager_tools(ctx: ToolContext) -> list[StructuredTool]:
    """As 12 ferramentas do gestor no WhatsApp, presas a quem esta falando.

    Cada uma confere de novo se o numero e de um gestor verificado. Preco e estoque
    sao sempre os que ele escreveu: a IA cuida so de titulo, descricao e foto.
    """
    box = Toolbox()

    def _storage() -> Any:
        return ctx.storage if ctx.storage is not None else build_object_storage(get_settings())

    def _update(product_identifier: str, **changes: Any) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        return catalog_admin_service.update_product(
            ctx.db,
            _find_product_id(ctx, product_identifier),
            source_channel="whatsapp_manager",
            actor_user=mgr.user,
            **changes,
        )

    def _attach_sent_photo(product_id: int, sku: str, mgr: Any, storage: Any) -> dict[str, Any]:
        return catalog_admin_service.attach_product_image(
            ctx.db,
            product_id=product_id,
            filename=ctx.media_filename or f"{sku.lower()}.png",
            content=ctx.media_bytes,
            storage=storage,
            role="original",
            is_primary=True,
            actor_user=mgr.user,
            source_channel="whatsapp_manager",
        )

    # Cadastro, preco e estoque

    @box.tool(
        "create_product",
        CreateProductToolInput,
        "Create a new retail product in DRAFT status using official manager price and stock.",
    )
    def create_product(
        sku: str,
        price: float,
        category_id: int | None,
        category_name: str | None,
        attach_uploaded_image: bool,
        **details: Any,
    ) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        if category_id is None:
            category_id = _choose_category(ctx, category_name, mgr.user)
        created = catalog_admin_service.create_product(
            ctx.db,
            sku=sku,
            category_id=category_id,
            price=Decimal(str(price)),
            source_channel="whatsapp_manager",
            actor_user=mgr.user,
            **details,
        )
        if attach_uploaded_image and ctx.media_bytes:
            created["attached_original_image"] = _attach_sent_photo(int(created["id"]), sku, mgr, _storage())
        return created

    @box.tool(
        "update_product",
        UpdateProductToolInput,
        "Update product details in DRAFT status and supersede prior approvals.",
    )
    def update_product(product_identifier: str, price: float | None, **changes: Any) -> dict[str, Any]:
        new_price = Decimal(str(price)) if price is not None else None
        return _update(product_identifier, price=new_price, **changes)

    @box.tool(
        "update_price",
        UpdatePriceToolInput,
        "Update official SQL price of a product and require new approval before publishing.",
    )
    def update_price(product_identifier: str, price: float) -> dict[str, Any]:
        return _update(product_identifier, price=Decimal(str(price)))

    @box.tool(
        "generate_product_image",
        GenerateProductImageToolInput,
        "Run AI Product Manager (Vision + Commercial Copy + Nano Banana) on product image and submit WhatsApp "
        "approval preview.",
    )
    def generate_product_image(
        product_identifier: str, style_hint: str, instructions: str | None
    ) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        product = _load_product_full(ctx.db, _find_product_id(ctx, product_identifier))
        storage = _storage()
        if not product.images and ctx.media_bytes:
            _attach_sent_photo(product.id, product.sku, mgr, storage)
        return run_ai_product_pipeline(
            ctx.db,
            product_id=product.id,
            storage=storage,
            settings=get_settings(),
            actor_user=mgr.user,
            style_hint=style_hint,
            instructions=instructions,
            approver_phone_e164=ctx.sender_phone_e164 or mgr.binding.external_id_e164,
            source_channel="whatsapp_manager",
            vision_provider=ctx.vision_provider,
            copy_provider=ctx.copy_provider,
            image_provider=ctx.image_provider,
            whatsapp_sender=ctx.whatsapp_sender,
        )

    @box.tool(
        "generate_description",
        GenerateDescriptionToolInput,
        "Generate commercial title/description via Gemini without altering official price or stock.",
    )
    def generate_description(product_identifier: str, instructions: str | None) -> dict[str, Any]:
        _require_verified_manager(ctx)
        product = _load_product_full(ctx.db, _find_product_id(ctx, product_identifier))
        category = product.category.name if product.category else None
        if product.images:
            photo = next((i for i in product.images if i.role == "original"), product.images[0])
            vision = (ctx.vision_provider or GeminiVisionProvider(settings=get_settings())).analyze_image(
                image_bytes=_storage().get_bytes(photo.storage_key),
                mime_type=photo.mime_type,
                user_caption=instructions or product.name,
            )
        else:
            vision = VisionAnalysisResult(
                summary=f"{product.name}: {product.description}", product_category=category or "geral"
            )
        copy = (ctx.copy_provider or GeminiCommercialCopyProvider(settings=get_settings())).generate_copy(
            product_name=product.name,
            sku=product.sku,
            category_name=category,
            existing_description=product.description,
            vision=vision,
            manager_instructions=instructions,
        )
        return _update(str(product.id), name=copy.commercial_title, description=copy.commercial_description)

    @box.tool(
        "list_products",
        ListProductsToolInput,
        "List catalog products across DRAFT, PENDING_APPROVAL and PUBLISHED states.",
    )
    def list_products(status_filter: str | None, search: str | None, limit: int) -> dict[str, Any]:
        _require_verified_manager(ctx)
        found = catalog_admin_service.list_admin_catalog(ctx.db, status_filter=status_filter, search=search)
        return {
            **{key: found[key] for key in ("total", "showcase_count", "showcase_limit")},
            "items": found["items"][:limit],
        }

    @box.tool(
        "search_inventory",
        SearchInventoryToolInput,
        "Hybrid SQL + semantic search across inventory and catalog including drafts.",
    )
    def search_inventory(**filters: Any) -> dict[str, Any]:
        _require_verified_manager(ctx)
        found = HybridSearchService().search(ctx.db, include_drafts=True, **filters)
        return {key: found[key] for key in ("total", "items", "match_modes")}

    @box.tool(
        "update_inventory",
        UpdateInventoryToolInput,
        "Update sellable SQL inventory count of a product.",
    )
    def update_inventory(product_identifier: str, quantity_available: int) -> dict[str, Any]:
        return _update(product_identifier, quantity_available=quantity_available)

    # Aprovacao e vitrine

    @box.tool(
        "submit_for_approval",
        SubmitForApprovalToolInput,
        "Create or promote draft version to PENDING_APPROVAL and send single-use code to WhatsApp manager.",
    )
    def submit_for_approval(product_identifier: str, ttl_hours: int) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        product_id = _find_product_id(ctx, product_identifier)
        phone = ctx.sender_phone_e164 or mgr.binding.external_id_e164
        request = catalog_admin_service.submit_for_approval(
            ctx.db,
            product_id=product_id,
            actor_user=mgr.user,
            approver_user_id=mgr.user.id,
            approver_phone_e164=phone,
            ttl_hours=ttl_hours,
            source_channel="whatsapp_manager",
        )
        product = _load_product_full(ctx.db, product_id)
        preview = format_approval_preview_message(
            product=product,
            version_number=request["version_number"],
            approval_code=request["approval_code"],
            ai_image_url=product.image_url or "",
            expires_at_iso=request["expires_at"],
        )
        dispatch = dispatch_approval_preview_whatsapp(
            ctx.db,
            message=preview,
            reference_code=request["code_hint"],
            approver_phone_e164=phone,
            whatsapp_sender=ctx.whatsapp_sender,
        )
        return {**request, "preview_message": preview, "whatsapp_dispatch": dispatch}

    @box.tool(
        "publish_product",
        PublishProductToolInput,
        "Publish a product version exclusively when given valid single-use WhatsApp approval code.",
    )
    def publish_product(approval_code: str, approval_id: int | None) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx, require_approve=True)
        code = approval_code.strip().upper()
        return catalog_admin_service.process_approval_decision(
            ctx.db,
            approval_id=approval_id if approval_id is not None else _find_approval_id(ctx, code),
            approval_code=code,
            decision="approve",
            decision_channel="whatsapp",
            approver_user=mgr.user,
        )

    @box.tool(
        "remove_from_catalog",
        RemoveFromCatalogToolInput,
        "Remove product from showcase or deactivate product.",
    )
    def remove_from_catalog(product_identifier: str, mode: str) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        product_id = _find_product_id(ctx, product_identifier)
        if mode.strip().lower() == "deactivate":
            return catalog_admin_service.delete_product(
                ctx.db, product_id, actor_user=mgr.user, source_channel="whatsapp_manager"
            )
        return catalog_admin_service.set_showcase_slot(
            ctx.db, product_id=product_id, is_featured=False, actor_user=mgr.user
        )

    @box.tool(
        "update_banner",
        UpdateBannerToolInput,
        "Update storefront banner headline, subtitle, badge or active visual theme.",
    )
    def update_banner(theme_slug: str | None, **texts: str | None) -> dict[str, Any]:
        mgr = _require_verified_manager(ctx)
        if theme_slug:
            apply_theme_preset(ctx.db, theme_slug=theme_slug, actor_user=mgr.user)
        tokens = {field: text.strip() for field, text in texts.items() if text}
        return store_config_service.update_store_settings(
            ctx.db,
            payload={
                "tagline": tokens.get("banner_subtitle") or tokens["banner_title"],
                "theme_tokens": tokens,
            },
            actor_user=mgr.user,
        )

    return box.tools
