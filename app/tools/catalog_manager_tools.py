"""Ferramentas deterministicas do WhatsApp Manager (todas validadas via backend e RBAC)."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.config import get_settings
from app.core.ai.product_copy import GeminiCommercialCopyProvider
from app.core.storage.factory import build_object_storage
from app.database.models import ApprovalRequest, Category, Product
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.multimodal.vision import GeminiVisionProvider
from app.services import catalog_admin_service, catalog_service, store_config_service
from app.services.ai_product_pipeline import (
    dispatch_approval_preview_whatsapp,
    format_approval_preview_message,
    run_ai_product_pipeline,
)
from app.services.catalog_admin_service import _load_product_full
from app.services.hybrid_search_service import HybridSearchService
from app.services.security import verify_password
from app.themes.theme_service import apply_theme_preset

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
    product_identifier: str = Field(..., description="Product ID or SKU (e.g. '11' or 'AKI-101')")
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
    mgr = getattr(ctx, "verified_manager", None)
    if mgr is None or not getattr(mgr, "can_manage_catalog", False):
        raise AuthorizationError(
            "Operação restrita a gestor com WhatsApp verificado (UserChannelBinding) e permissão catalog.write."
        )
    if require_approve and not getattr(mgr, "can_approve_publish", False):
        raise AuthorizationError(
            "Sua conta não possui permissão de publicação no WhatsApp (catalog.publish_whatsapp)."
        )
    return mgr


def _resolve_product_id(ctx: ToolContext, identifier: str) -> int:
    raw = str(identifier or "").strip()
    if raw.isdigit():
        prod = ctx.db.get(Product, int(raw))
        if prod is not None:
            return prod.id
    prod = ctx.db.scalar(
        select(Product).where(Product.sku.ilike(raw))
    ) or ctx.db.scalar(select(Product).where(Product.slug.ilike(raw)))
    if prod is None:
        raise ResourceNotFoundError(f"Produto '{identifier}' não encontrado no catálogo.")
    return prod.id


def _resolve_storage(ctx: ToolContext) -> Any:
    if getattr(ctx, "storage", None) is not None:
        return ctx.storage
    return build_object_storage(get_settings())


def build_catalog_manager_tools(
    ctx: ToolContext,
    safe_call: Any,
) -> list[StructuredTool]:
    """Constroi os 12 StructuredTools deterministicos do WhatsApp Manager."""

    def _create_product(
        name: str,
        sku: str,
        price: float,
        description: str,
        quantity_available: int = 0,
        category_id: int | None = None,
        category_name: str | None = None,
        attach_uploaded_image: bool = True,
    ) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            resolved_cat_id = category_id
            if resolved_cat_id is None and category_name:
                cat = ctx.db.scalar(
                    select(Category).where(Category.name.ilike(category_name.strip()))
                )
                if cat is None:
                    created_cat = catalog_admin_service.create_category(
                        ctx.db,
                        name=category_name.strip(),
                        actor_user=mgr.user,
                    )
                    resolved_cat_id = int(created_cat["id"])
                else:
                    resolved_cat_id = cat.id
            if resolved_cat_id is None:
                first_cat = ctx.db.scalar(
                    select(Category).where(Category.is_active.is_(True)).order_by(Category.id.asc())
                )
                if first_cat is None:
                    created_cat = catalog_admin_service.create_category(
                        ctx.db, name="Geral", actor_user=mgr.user
                    )
                    resolved_cat_id = int(created_cat["id"])
                else:
                    resolved_cat_id = first_cat.id

            created = catalog_admin_service.create_product(
                ctx.db,
                name=name,
                sku=sku,
                category_id=resolved_cat_id,
                price=Decimal(str(price)),
                description=description,
                quantity_available=quantity_available,
                source_channel="whatsapp_manager",
                actor_user=mgr.user,
            )
            if attach_uploaded_image and getattr(ctx, "media_bytes", None):
                img_res = catalog_admin_service.attach_product_image(
                    ctx.db,
                    product_id=int(created["id"]),
                    filename=ctx.media_filename or f"{sku.lower()}.png",
                    content=ctx.media_bytes,
                    storage=_resolve_storage(ctx),
                    role="original",
                    is_primary=True,
                    actor_user=mgr.user,
                    source_channel="whatsapp_manager",
                )
                created["attached_original_image"] = img_res
            return created

        return json.dumps(safe_call("create_product", _exec), ensure_ascii=False)

    def _update_product(
        product_identifier: str,
        name: str | None = None,
        description: str | None = None,
        price: float | None = None,
        quantity_available: int | None = None,
        category_id: int | None = None,
    ) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            return catalog_admin_service.update_product(
                ctx.db,
                pid,
                name=name,
                category_id=category_id,
                price=Decimal(str(price)) if price is not None else None,
                description=description,
                quantity_available=quantity_available,
                source_channel="whatsapp_manager",
                actor_user=mgr.user,
            )

        return json.dumps(safe_call("update_product", _exec), ensure_ascii=False)

    def _update_price(product_identifier: str, price: float) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            return catalog_admin_service.update_product(
                ctx.db,
                pid,
                price=Decimal(str(price)),
                source_channel="whatsapp_manager",
                actor_user=mgr.user,
            )

        return json.dumps(safe_call("update_price", _exec), ensure_ascii=False)

    def _generate_product_image(
        product_identifier: str,
        style_hint: str = "clean_studio",
        instructions: str | None = None,
    ) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            storage = _resolve_storage(ctx)
            prod = _load_product_full(ctx.db, pid)
            if not (prod.images or []) and getattr(ctx, "media_bytes", None):
                catalog_admin_service.attach_product_image(
                    ctx.db,
                    product_id=pid,
                    filename=ctx.media_filename or f"{prod.sku.lower()}.png",
                    content=ctx.media_bytes,
                    storage=storage,
                    role="original",
                    is_primary=True,
                    actor_user=mgr.user,
                    source_channel="whatsapp_manager",
                )
            return run_ai_product_pipeline(
                ctx.db,
                product_id=pid,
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

        return json.dumps(safe_call("generate_product_image", _exec), ensure_ascii=False)

    def _generate_description(product_identifier: str, instructions: str | None = None) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            prod = _load_product_full(ctx.db, pid)
            cfg = get_settings()
            storage = _resolve_storage(ctx)

            from app.multimodal.vision import VisionAnalysisResult

            if prod.images:
                orig = next((i for i in prod.images if i.role == "original"), prod.images[0])
                raw = storage.get_bytes(orig.storage_key)
                vp = ctx.vision_provider or GeminiVisionProvider(settings=cfg)
                vision_res = vp.analyze_image(
                    image_bytes=raw, mime_type=orig.mime_type, user_caption=instructions or prod.name
                )
            else:
                vision_res = VisionAnalysisResult(
                    summary=f"{prod.name}: {prod.description}",
                    product_category=prod.category.name if prod.category else "geral",
                )

            cp = ctx.copy_provider or GeminiCommercialCopyProvider(settings=cfg)
            copy_res = cp.generate_copy(
                product_name=prod.name,
                sku=prod.sku,
                category_name=prod.category.name if prod.category else None,
                existing_description=prod.description,
                vision=vision_res,
                manager_instructions=instructions,
            )
            return catalog_admin_service.update_product(
                ctx.db,
                pid,
                name=copy_res.commercial_title,
                description=copy_res.commercial_description,
                source_channel="whatsapp_manager",
                actor_user=mgr.user,
            )

        return json.dumps(safe_call("generate_description", _exec), ensure_ascii=False)

    def _list_products(
        status_filter: str | None = None,
        search: str | None = None,
        limit: int = 20,
    ) -> str:
        def _exec() -> dict[str, Any]:
            _require_verified_manager(ctx)
            res = catalog_admin_service.list_admin_catalog(
                ctx.db,
                status_filter=status_filter,
                search=search,
            )
            return {
                "total": res["total"],
                "showcase_count": res["showcase_count"],
                "showcase_limit": res["showcase_limit"],
                "items": res["items"][:limit],
            }

        return json.dumps(safe_call("list_products", _exec), ensure_ascii=False)

    def _search_inventory(
        query: str | None = None,
        category_slug: str | None = None,
        limit: int = 10,
    ) -> str:
        def _exec() -> dict[str, Any]:
            _require_verified_manager(ctx)
            res = HybridSearchService().search(
                ctx.db,
                query=query,
                category_slug=category_slug,
                include_drafts=True,
                limit=limit,
            )
            return {
                "total": res["total"],
                "items": res["items"],
                "match_modes": res["match_modes"],
            }

        return json.dumps(safe_call("search_inventory", _exec), ensure_ascii=False)

    def _update_inventory(product_identifier: str, quantity_available: int) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            return catalog_admin_service.update_product(
                ctx.db,
                pid,
                quantity_available=quantity_available,
                source_channel="whatsapp_manager",
                actor_user=mgr.user,
            )

        return json.dumps(safe_call("update_inventory", _exec), ensure_ascii=False)

    def _submit_for_approval(product_identifier: str, ttl_hours: int = 24) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            phone = ctx.sender_phone_e164 or mgr.binding.external_id_e164
            sub = catalog_admin_service.submit_for_approval(
                ctx.db,
                product_id=pid,
                actor_user=mgr.user,
                approver_user_id=mgr.user.id,
                approver_phone_e164=phone,
                ttl_hours=ttl_hours,
                source_channel="whatsapp_manager",
            )
            prod = _load_product_full(ctx.db, pid)
            preview = format_approval_preview_message(
                product=prod,
                version_number=sub["version_number"],
                approval_code=sub["approval_code"],
                ai_image_url=prod.image_url or "",
                expires_at_iso=sub["expires_at"],
            )
            dispatch = dispatch_approval_preview_whatsapp(
                ctx.db,
                message=preview,
                reference_code=sub["code_hint"],
                approver_phone_e164=phone,
                whatsapp_sender=ctx.whatsapp_sender,
            )
            return {**sub, "preview_message": preview, "whatsapp_dispatch": dispatch}

        return json.dumps(safe_call("submit_for_approval", _exec), ensure_ascii=False)

    def _publish_product(approval_code: str, approval_id: int | None = None) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx, require_approve=True)
            code = approval_code.strip().upper()
            target_ap_id = approval_id
            if target_ap_id is None:
                hint = code[:6] + "***"
                for ap in ctx.db.scalars(
                    select(ApprovalRequest)
                    .where(ApprovalRequest.state == "PENDING_APPROVAL", ApprovalRequest.code_hint == hint)
                    .order_by(ApprovalRequest.id.desc())
                ).all():
                    if verify_password(code, ap.approval_code_hash):
                        target_ap_id = ap.id
                        break
            if target_ap_id is None:
                raise ResourceNotFoundError(
                    f"Solicitação de aprovação para código '{code}' não encontrada ou já processada."
                )
            return catalog_admin_service.process_approval_decision(
                ctx.db,
                approval_id=target_ap_id,
                approval_code=code,
                decision="approve",
                decision_channel="whatsapp",
                approver_user=mgr.user,
            )

        return json.dumps(safe_call("publish_product", _exec), ensure_ascii=False)

    def _remove_from_catalog(product_identifier: str, mode: str = "showcase") -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            pid = _resolve_product_id(ctx, product_identifier)
            if mode.strip().lower() == "deactivate":
                return catalog_admin_service.delete_product(
                    ctx.db, pid, actor_user=mgr.user, source_channel="whatsapp_manager"
                )
            return catalog_admin_service.set_showcase_slot(
                ctx.db, product_id=pid, is_featured=False, actor_user=mgr.user
            )

        return json.dumps(safe_call("remove_from_catalog", _exec), ensure_ascii=False)

    def _update_banner(
        banner_title: str,
        banner_subtitle: str | None = None,
        banner_badge: str | None = None,
        theme_slug: str | None = None,
    ) -> str:
        def _exec() -> dict[str, Any]:
            mgr = _require_verified_manager(ctx)
            if theme_slug:
                apply_theme_preset(ctx.db, theme_slug=theme_slug, actor_user=mgr.user)
            tokens: dict[str, str] = {"banner_title": banner_title.strip()}
            if banner_subtitle:
                tokens["banner_subtitle"] = banner_subtitle.strip()
            if banner_badge:
                tokens["banner_badge"] = banner_badge.strip()
            return store_config_service.update_store_settings(
                ctx.db,
                payload={
                    "tagline": banner_subtitle.strip() if banner_subtitle else banner_title.strip(),
                    "theme_tokens": tokens,
                },
                actor_user=mgr.user,
            )

        return json.dumps(safe_call("update_banner", _exec), ensure_ascii=False)

    return [
        StructuredTool.from_function(
            func=_create_product,
            name="create_product",
            description="Create a new retail product in DRAFT status using official manager price and stock.",
            args_schema=CreateProductToolInput,
        ),
        StructuredTool.from_function(
            func=_update_product,
            name="update_product",
            description="Update product details in DRAFT status and supersede prior approvals.",
            args_schema=UpdateProductToolInput,
        ),
        StructuredTool.from_function(
            func=_update_price,
            name="update_price",
            description="Update official SQL price of a product and require new approval before publishing.",
            args_schema=UpdatePriceToolInput,
        ),
        StructuredTool.from_function(
            func=_generate_product_image,
            name="generate_product_image",
            description="Run AI Product Manager (Vision + Commercial Copy + Nano Banana) on product image and submit WhatsApp approval preview.",
            args_schema=GenerateProductImageToolInput,
        ),
        StructuredTool.from_function(
            func=_generate_description,
            name="generate_description",
            description="Generate commercial title/description via Gemini without altering official price or stock.",
            args_schema=GenerateDescriptionToolInput,
        ),
        StructuredTool.from_function(
            func=_list_products,
            name="list_products",
            description="List catalog products across DRAFT, PENDING_APPROVAL and PUBLISHED states.",
            args_schema=ListProductsToolInput,
        ),
        StructuredTool.from_function(
            func=_search_inventory,
            name="search_inventory",
            description="Hybrid SQL + semantic search across inventory and catalog including drafts.",
            args_schema=SearchInventoryToolInput,
        ),
        StructuredTool.from_function(
            func=_update_inventory,
            name="update_inventory",
            description="Update sellable SQL inventory count of a product.",
            args_schema=UpdateInventoryToolInput,
        ),
        StructuredTool.from_function(
            func=_submit_for_approval,
            name="submit_for_approval",
            description="Create or promote draft version to PENDING_APPROVAL and send single-use code to WhatsApp manager.",
            args_schema=SubmitForApprovalToolInput,
        ),
        StructuredTool.from_function(
            func=_publish_product,
            name="publish_product",
            description="Publish a product version exclusively when given valid single-use WhatsApp approval code.",
            args_schema=PublishProductToolInput,
        ),
        StructuredTool.from_function(
            func=_remove_from_catalog,
            name="remove_from_catalog",
            description="Remove product from showcase or deactivate product.",
            args_schema=RemoveFromCatalogToolInput,
        ),
        StructuredTool.from_function(
            func=_update_banner,
            name="update_banner",
            description="Update storefront banner headline, subtitle, badge or active visual theme.",
            args_schema=UpdateBannerToolInput,
        ),
    ]
