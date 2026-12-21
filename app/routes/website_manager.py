"""Rotas administrativas do Website Manager, Vitrine, Temas e armazenamento local seguro."""

from __future__ import annotations

import mimetypes
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.storage.base import ObjectStorage, normalize_storage_key
from app.core.workers.queue import (
    InlineJobQueue,
    JobQueue,
    build_job_queue,
    get_job_status,
    list_recent_jobs,
)
from app.database.models import StoreSettings, User
from app.database.session import get_db
from app.exceptions import AuthenticationError, AuthorizationError, ConfigurationError, ResourceNotFoundError
from app.multimodal.audio_stt import (
    FallbackSpeechToTextProvider,
    GeminiSpeechToTextProvider,
)
from app.multimodal.capabilities import ALLOWED_FAVICON_EXTENSIONS, validate_audio_upload
from app.routes.deps import (
    get_app_settings,
    get_current_user_optional,
    require_permission,
    require_website_stepup_2fa,
)
from app.services import ai_product_pipeline, catalog_admin_service, catalog_service
from app.services.hybrid_search_service import HybridSearchService
from app.services.rbac_service import is_panel_role
from app.services.upload_security import read_upload_bounded
from app.themes.presets import list_theme_presets
from app.themes.theme_service import apply_theme_preset

router = APIRouter(prefix="/api/v1/admin/website", tags=["Website Manager & Themes"])
storage_public_router = APIRouter(include_in_schema=False)


class VariantInput(BaseModel):
    sku: str | None = Field(default=None, max_length=64)
    title: str = Field(..., min_length=1, max_length=160)
    barcode: str | None = Field(default=None, max_length=64)
    price_override: Decimal | None = Field(default=None, ge=0)
    stock_available: int = Field(default=0, ge=0)


class AttributeInput(BaseModel):
    key: str = Field(..., min_length=1, max_length=64)
    value: str = Field(..., min_length=1, max_length=160)
    unit: str | None = Field(default=None, max_length=32)


class CategoryCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    parent_id: int | None = None
    display_order: int = 0


class ProductCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=200)
    sku: str = Field(..., min_length=2, max_length=64)
    category_id: int = Field(..., ge=1)
    price: Decimal = Field(..., ge=0)
    description: str = Field(..., min_length=2, max_length=4000)
    quantity_available: int = Field(default=0, ge=0)
    specifications: dict[str, Any] = Field(default_factory=dict)
    attributes: list[AttributeInput] = Field(default_factory=list)
    variants: list[VariantInput] = Field(default_factory=list)
    publish_immediately: bool | None = None


class ProductUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=200)
    category_id: int | None = Field(default=None, ge=1)
    price: Decimal | None = Field(default=None, ge=0)
    description: str | None = Field(default=None, min_length=2, max_length=4000)
    quantity_available: int | None = Field(default=None, ge=0)
    specifications: dict[str, Any] | None = None
    attributes: list[AttributeInput] | None = None
    variants: list[VariantInput] | None = None
    publish_immediately: bool | None = None


class ShowcaseToggleRequest(BaseModel):
    is_featured: bool
    position: int | None = Field(default=None, ge=1, le=100)


class ApprovalSubmitRequest(BaseModel):
    approver_user_id: int | None = Field(default=None, ge=1)
    approver_phone_e164: str | None = Field(default=None, max_length=32)
    ttl_hours: int = Field(default=24, ge=1, le=168)


class WebApprovalAttemptRequest(BaseModel):
    approval_code: str = Field(..., min_length=4, max_length=64)
    decision: str = Field(default="approve")
    rejection_reason: str | None = None


class ThemeApplyRequest(BaseModel):
    store_name: str | None = Field(default=None, min_length=2, max_length=120)
    showcase_limit: int | None = Field(default=None, ge=1, le=100)


class AIGenerateRequest(BaseModel):
    style_hint: str = Field(default="clean_studio", max_length=48)
    instructions: str | None = Field(default=None, max_length=600)
    apply_generated_title: bool = True
    approver_phone_e164: str | None = Field(default=None, max_length=32)
    run_inline: bool = False


class AIReviewGenerateRequest(BaseModel):
    style_hint: str = Field(default="clean_studio", max_length=48)
    instructions: str | None = Field(default=None, max_length=600)
    custom_prompt: str | None = Field(default=None, max_length=1200)
    generate_image: bool | None = None
    require_image: bool = False


class AIReviewApproveRequest(BaseModel):
    version_id: int = Field(..., ge=1)
    apply_title: bool = True
    apply_description: bool = True
    apply_image: bool = True
    override_title: str | None = Field(default=None, min_length=2, max_length=200)
    override_description: str | None = Field(default=None, min_length=2, max_length=4000)
    publish: bool = True


class AIReviewRejectRequest(BaseModel):
    version_id: int = Field(..., ge=1)
    reason: str | None = Field(default=None, max_length=300)


def _get_object_storage(request: Request) -> ObjectStorage:
    return request.app.state.object_storage


def _get_job_queue(request: Request) -> JobQueue:
    queue = getattr(request.app.state, "job_queue", None)
    if queue is not None:
        return queue
    return build_job_queue(
        getattr(request.app.state, "settings", None),
        redis_client=getattr(request.app.state, "redis_client", None),
    )


@router.get("/categories", summary="List categories for Website Manager")
def list_manager_categories(
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return {"items": [c.model_dump(mode="json") for c in catalog_service.list_categories(db)]}


@router.post("/categories", status_code=status.HTTP_201_CREATED, summary="Create product category")
def create_manager_category(
    payload: CategoryCreateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return catalog_admin_service.create_category(
        db,
        name=payload.name,
        description=payload.description,
        parent_id=payload.parent_id,
        display_order=payload.display_order,
        actor_user=actor,
    )


@router.get("/products", summary="List all catalog products including drafts and pending approvals")
def list_manager_products(
    include_inactive: bool = Query(default=False),
    status_filter: str | None = Query(default=None, max_length=32),
    q: str | None = Query(default=None, max_length=120),
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return catalog_admin_service.list_admin_catalog(
        db,
        include_inactive=include_inactive,
        status_filter=status_filter,
        search=q,
    )


@router.post("/products", status_code=status.HTTP_201_CREATED, summary="Create product in DRAFT state")
def create_manager_product(
    payload: ProductCreateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return catalog_admin_service.create_product(
        db,
        name=payload.name,
        sku=payload.sku,
        category_id=payload.category_id,
        price=payload.price,
        description=payload.description,
        quantity_available=payload.quantity_available,
        specifications=payload.specifications,
        attributes=[a.model_dump() for a in payload.attributes],
        variants=[v.model_dump() for v in payload.variants],
        actor_user=actor,
        publish_immediately=payload.publish_immediately,
    )


@router.get("/products/next-sku", summary="Suggest next sequential SKU based on existing products")
def get_next_sequential_sku(
    prefix: str | None = Query(default=None, max_length=32),
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return catalog_admin_service.suggest_next_sku(db, prefix=prefix)


@router.get("/products/{product_id}", summary="Get full admin detail of a product including drafts")
def get_manager_product_detail(
    product_id: int,
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    from app.services.catalog_service import serialize_product

    return serialize_product(catalog_admin_service._load_product_full(db, product_id)).model_dump(
        mode="json"
    )


@router.put("/products/{product_id}", summary="Update product, create new DRAFT version, supersede old approvals")
def update_manager_product(
    product_id: int,
    payload: ProductUpdateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return catalog_admin_service.update_product(
        db,
        product_id,
        name=payload.name,
        category_id=payload.category_id,
        price=payload.price,
        description=payload.description,
        quantity_available=payload.quantity_available,
        specifications=payload.specifications,
        attributes=[a.model_dump() for a in payload.attributes] if payload.attributes is not None else None,
        variants=[v.model_dump() for v in payload.variants] if payload.variants is not None else None,
        actor_user=actor,
        publish_immediately=payload.publish_immediately,
    )


@router.delete("/products/{product_id}", summary="Deactivate product and remove from showcase")
def delete_manager_product(
    product_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return catalog_admin_service.delete_product(db, product_id, actor_user=actor)


@router.post(
    "/products/transcribe-description",
    summary="Transcribe microphone audio into product description field",
)
async def transcribe_product_description(
    request: Request,
    file: UploadFile = File(...),
    transcript_hint: str | None = Form(default=None),
    settings: Settings = Depends(get_app_settings),
    _actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    """Transcreve fala do administrador (desktop ou celular) para preencher a descrição original."""
    content = await read_upload_bounded(file, max_bytes=settings.max_upload_size_bytes)
    mime_type = validate_audio_upload(
        filename=file.filename or "descricao_produto.webm",
        content=content,
        max_size_bytes=settings.max_upload_size_bytes,
    )

    stt_provider = getattr(request.app.state, "admin_stt_provider", None) or getattr(
        getattr(request.app.state, "multimodal_service", None),
        "_stt_override",
        None,
    )
    if stt_provider is None:
        if settings.is_gemini_configured:
            stt_provider = GeminiSpeechToTextProvider(settings=settings)
        elif transcript_hint and transcript_hint.strip():
            stt_provider = FallbackSpeechToTextProvider()
        else:
            raise ConfigurationError(
                "Erro de API KEY: GOOGLE_API_KEY não está configurada ou é inválida no arquivo .env. "
                "Configure uma chave válida do Gemini para preencher a descrição por voz.",
                details={"env_var": "GOOGLE_API_KEY", "scope": "product_voice_stt"},
            )

    result = stt_provider.transcribe(
        audio_bytes=content,
        mime_type=mime_type,
        language="pt-BR",
        transcript_hint=transcript_hint,
    )
    cleaned_transcript = " ".join((result.transcript or "").split()).strip()
    return {
        "transcript": cleaned_transcript,
        "provider": result.provider,
        "is_live_ai": result.is_live_ai,
    }


@router.get("/products/{product_id}/history", summary="Inspect product versions, prices, approvals and audit logs")
def product_history(
    product_id: int,
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return catalog_admin_service.get_product_history(db, product_id)


@router.post("/products/{product_id}/images", status_code=status.HTTP_201_CREATED, summary="Upload product image")
async def upload_product_image(
    product_id: int,
    file: UploadFile = File(...),
    role: str = Form(default="original"),
    is_primary: bool = Form(default=True),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_object_storage),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    content = await read_upload_bounded(file, max_bytes=settings.max_upload_size_bytes)
    return catalog_admin_service.attach_product_image(
        db,
        product_id=product_id,
        filename=file.filename or "product.png",
        content=content,
        storage=storage,
        role=role,
        is_primary=is_primary,
        actor_user=actor,
    )


@router.post("/products/{product_id}/showcase", summary="Toggle showcase highlight respecting configurable limit")
def toggle_product_showcase(
    product_id: int,
    payload: ShowcaseToggleRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("website.manage")),
) -> dict[str, Any]:
    return catalog_admin_service.set_showcase_slot(
        db,
        product_id=product_id,
        is_featured=payload.is_featured,
        position=payload.position,
        actor_user=actor,
    )


@router.post("/products/{product_id}/submit-approval", summary="Submit product version to WhatsApp approval queue")
def submit_product_approval(
    product_id: int,
    payload: ApprovalSubmitRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return catalog_admin_service.submit_for_approval(
        db,
        product_id=product_id,
        actor_user=actor,
        approver_user_id=payload.approver_user_id,
        approver_phone_e164=payload.approver_phone_e164,
        ttl_hours=payload.ttl_hours,
    )


@router.post(
    "/products/{product_id}/ai-generate",
    summary="Run or enqueue AI Product Manager pipeline (Vision + Copy + Nano Banana + Approval)",
)
def trigger_ai_product_pipeline(
    product_id: int,
    request: Request,
    payload: AIGenerateRequest | None = None,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_object_storage),
) -> Response:
    from fastapi.responses import JSONResponse

    body = payload or AIGenerateRequest()
    product = catalog_admin_service._load_product_full(db, product_id)
    if not (product.images or []):
        from app.exceptions import DomainValidationError

        raise DomainValidationError(
            "Envie uma imagem original antes de executar o pipeline de IA (Nano Banana)."
        )

    queue: JobQueue = (
        InlineJobQueue(settings=settings) if body.run_inline else _get_job_queue(request)
    )
    res = queue.enqueue_ai_pipeline(
        db,
        product_id=product_id,
        requested_by_user_id=actor.id,
        storage=storage,
        payload={
            "style_hint": body.style_hint,
            "instructions": body.instructions,
            "apply_generated_title": body.apply_generated_title,
            "approver_phone_e164": body.approver_phone_e164,
            "source_channel": "web_admin",
        },
    )
    code = status.HTTP_202_ACCEPTED if res.get("status") == "QUEUED" else status.HTTP_200_OK
    return JSONResponse(status_code=code, content=res)


@router.post(
    "/products/{product_id}/ai-review",
    summary="Generate side-by-side AI review (title, copy, Nano Banana image) before admin approval",
)
def generate_product_ai_review(
    product_id: int,
    request: Request,
    payload: AIReviewGenerateRequest | None = None,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
    settings: Settings = Depends(get_app_settings),
    storage: ObjectStorage = Depends(_get_object_storage),
) -> dict[str, Any]:
    body = payload or AIReviewGenerateRequest()
    return ai_product_pipeline.run_product_ai_review(
        db,
        product_id=product_id,
        storage=storage,
        settings=settings,
        actor_user=actor,
        style_hint=body.style_hint,
        instructions=body.instructions,
        custom_prompt=body.custom_prompt,
        generate_image=(True if body.require_image else body.generate_image),
        allow_image_fallback_on_quota=not body.require_image,
        vision_provider=getattr(request.app.state, "product_vision_provider", None),
        copy_provider=getattr(request.app.state, "product_copy_provider", None),
        image_provider=getattr(request.app.state, "product_image_provider", None),
    )


@router.post(
    "/products/{product_id}/ai-review/approve",
    summary="Approve AI review proposal and publish product without changing price or stock",
)
def approve_product_ai_review_route(
    product_id: int,
    payload: AIReviewApproveRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return ai_product_pipeline.approve_product_ai_review(
        db,
        product_id=product_id,
        version_id=payload.version_id,
        actor_user=actor,
        apply_title=payload.apply_title,
        apply_description=payload.apply_description,
        apply_image=payload.apply_image,
        override_title=payload.override_title,
        override_description=payload.override_description,
        publish=payload.publish,
    )


@router.post(
    "/products/{product_id}/ai-review/reject",
    summary="Reject AI review proposal preserving original product data",
)
def reject_product_ai_review_route(
    product_id: int,
    payload: AIReviewRejectRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    return ai_product_pipeline.reject_product_ai_review(
        db,
        product_id=product_id,
        version_id=payload.version_id,
        reason=payload.reason,
        actor_user=actor,
    )


@router.get("/jobs", summary="List recent AI background jobs")
def list_ai_jobs(
    product_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return {"items": list_recent_jobs(db, product_id=product_id, limit=limit)}


@router.get("/jobs/{job_id}", summary="Inspect AI background job status and result")
def get_ai_job_detail(
    job_id: str,
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    return get_job_status(db, job_id)


@router.post(
    "/approvals/{approval_id}/decide",
    summary="Reject or verify web-admin approval restriction (publication blocked outside WhatsApp)",
)
def web_admin_approval_gate(
    approval_id: int,
    payload: WebApprovalAttemptRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("catalog.write")),
) -> dict[str, Any]:
    decision = "reject" if payload.decision.strip().lower() == "reject" else "approve"
    return catalog_admin_service.process_approval_decision(
        db,
        approval_id=approval_id,
        approval_code=payload.approval_code,
        decision=decision,
        decision_channel="web_admin",
        approver_user=actor,
        rejection_reason=payload.rejection_reason,
    )


@router.get("/search", summary="Admin hybrid SQL+vector catalog search (includes drafts)")
def admin_hybrid_search(
    q: str | None = Query(default=None, max_length=120),
    category: str | None = Query(default=None, max_length=140),
    attr_key: str | None = Query(default=None, max_length=64),
    attr_val: str | None = Query(default=None, max_length=160),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("catalog.read")),
) -> dict[str, Any]:
    attrs = {attr_key: attr_val} if attr_key and attr_val else None
    res = HybridSearchService().search(
        db,
        query=q,
        category_slug=category,
        attribute_filters=attrs,
        include_drafts=True,
        limit=limit,
    )
    return {
        "total": res["total"],
        "items": res["items"],
        "match_modes": res["match_modes"],
    }


@router.get("/themes", summary="List available ALPHATRIX THEMES presets")
def get_themes(
    _actor: User = Depends(require_permission("store.manage")),
) -> dict[str, Any]:
    return {"items": list_theme_presets()}


@router.post("/themes/{theme_slug}/apply", summary="Apply a retail visual theme preset (2FA required)")
def apply_theme(
    theme_slug: str,
    payload: ThemeApplyRequest | None = None,
    db: Session = Depends(get_db),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    body = payload or ThemeApplyRequest()
    return apply_theme_preset(
        db,
        theme_slug=theme_slug,
        actor_user=actor,
        store_name=body.store_name,
        showcase_limit=body.showcase_limit,
    )


_PUBLIC_STORAGE_PREFIXES = ("products/", "website/logos/", "website/favicons/")
_ADMIN_STAGING_STORAGE_PREFIXES = ("website/logo_proposals/", "website/palette_refs/")


def _is_active_approved_brand_asset(db: Session, normalized_key: str) -> bool:
    row = db.scalar(select(StoreSettings).where(StoreSettings.store_key == "default"))
    if row is None or not isinstance(row.theme_tokens_json, dict):
        return False
    tokens = row.theme_tokens_json
    return normalized_key in {
        str(tokens.get("logo_storage_key") or "").strip(),
        str(tokens.get("favicon_storage_key") or "").strip(),
    }


@storage_public_router.get("/storage/{storage_key:path}")
def serve_local_storage_object(
    storage_key: str,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    storage: ObjectStorage = Depends(_get_object_storage),
) -> Response:
    """Serve objetos autorizados com whitelist de prefixo, controle de acesso e sandbox SVG."""
    try:
        normalized = normalize_storage_key(storage_key)
    except ValueError as exc:
        raise ResourceNotFoundError("Arquivo inválido.") from exc

    ext = Path(normalized).suffix.lower()
    if ext not in ALLOWED_FAVICON_EXTENSIONS:
        raise ResourceNotFoundError("Tipo de arquivo não autorizado para entrega pública.")

    is_public_prefix = normalized.startswith(_PUBLIC_STORAGE_PREFIXES)
    is_admin_staging = normalized.startswith(_ADMIN_STAGING_STORAGE_PREFIXES)
    if not is_public_prefix:
        if is_admin_staging:
            if not _is_active_approved_brand_asset(db, normalized):
                if current_user is None:
                    raise AuthenticationError("Autenticação administrativa exigida para prévia interna.")
                if not is_panel_role(current_user.role):
                    raise AuthorizationError("Permissão insuficiente para acessar prévia interna.")
        else:
            raise ResourceNotFoundError("Arquivo fora dos prefixos autorizados.")

    raw = storage.get_bytes(normalized)
    mime_type, _ = mimetypes.guess_type(normalized)
    headers = {"X-Content-Type-Options": "nosniff"}
    if ext == ".svg":
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'none'"
    return Response(
        content=raw,
        media_type=mime_type or "application/octet-stream",
        headers=headers,
    )
