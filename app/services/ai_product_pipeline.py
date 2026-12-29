"""Foto do produto vira anuncio: a IA olha a foto, escreve o texto, melhora a imagem e pede aprovacao."""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.ai.image_generation import (
    build_image_generator_provider,
    ImageGeneratorProvider,
)
from app.core.ai.product_copy import (
    CommercialCopyProvider,
    GeminiCommercialCopyProvider,
)
from app.core.audit import record_audit_log
from app.core.storage.base import ObjectStorage
from app.database.base import utc_now
from app.database.models import (
    NotificationDispatchLog,
    NotificationRecipient,
    Product,
    ProductImage,
    ProductVersion,
    User,
    UserChannelBinding,
)
from app.exceptions import DomainValidationError, ExternalServiceError
from app.logging_config import redact_sensitive_text
from app.multimodal.capabilities import sanitize_media_filename
from app.multimodal.vision import GeminiVisionProvider, VisionProvider
from app.services import catalog_admin_service, store_config_service
from app.services.catalog_admin_service import (
    _build_version_snapshot,
    _load_product_full,
    _validate_image_bytes,
)
from app.services.notice_pace import is_paced
from app.services.staff_notifications import CONNECTED_DEFAULT, addressed_to, extract_phone_from_jid, with_company_header
from app.services.whatsapp_cloud_service import build_whatsapp_sender

logger = logging.getLogger(__name__)


def _ext_for_mime(mime_type: str) -> str:
    lower = (mime_type or "").lower()
    if "jpeg" in lower or "jpg" in lower:
        return ".jpg"
    if "webp" in lower:
        return ".webp"
    return ".png"


def _resolve_original_image(product: Product) -> ProductImage:
    images = list(product.images or [])
    for img in images:
        if img.role == "original":
            return img
    if images:
        return images[0]
    raise DomainValidationError(
        "Produto não possui imagem original enviada para processar no pipeline de IA.",
        details={"product_id": product.id, "sku": product.sku},
    )


def format_approval_preview_message(
    *,
    product: Product,
    version_number: int,
    approval_code: str,
    ai_image_url: str,
    expires_at_iso: str,
) -> str:
    """Formata mensagem estruturada de previa para aprovacao exclusiva via WhatsApp."""
    price_str = f"R$ {Decimal(product.price):.2f}".replace(".", ",")
    sellable = product.inventory.sellable_quantity if product.inventory else 0
    short_desc = (product.description or "").strip().replace("\n", " ")[:280]
    return "\n".join(
        [
            "APROVACAO DE CATALOGO",
            f"Produto: {product.name}",
            f"SKU: {product.sku}",
            f"Versao: v{version_number}",
            f"Preco oficial: {price_str}",
            f"Estoque disponivel: {sellable}",
            f"Descricao: {short_desc}",
            f"Previa visual: {ai_image_url}",
            f"Codigo: {approval_code}",
            f"Valido ate: {expires_at_iso}",
            f"Responda APROVAR {approval_code} ou REJEITAR {approval_code} motivo",
        ]
    )


def _resolve_manager_phones(
    db: Session,
    *,
    explicit_phone: str | None = None,
) -> list[tuple[str, str]]:
    if explicit_phone and explicit_phone.strip():
        return [("Gestor Responsável", explicit_phone.strip())]

    bindings = list(
        db.scalars(
            select(UserChannelBinding).where(
                UserChannelBinding.is_verified.is_(True),
                UserChannelBinding.can_approve_publish.is_(True),
                UserChannelBinding.channel.in_(("whatsapp", "meta_whatsapp", "wuzapi", "evolution")),
            )
        ).all()
    )
    if bindings:
        return [
            (b.user.full_name, str(b.external_id_e164))
            for b in bindings
            if b.external_id_e164
        ]

    recipients = list(
        db.scalars(
            select(NotificationRecipient).where(
                NotificationRecipient.event_type.in_(("delivery_manager", "human_handoff", "sales_reservation")),
                NotificationRecipient.is_active.is_(True),
            )
        ).all()
    )
    if recipients:
        first = recipients[0]
        return [(first.recipient_name, first.whatsapp_phone)]

    return []


def dispatch_approval_preview_whatsapp(
    db: Session,
    *,
    message: str,
    reference_code: str,
    approver_phone_e164: str | None = None,
    whatsapp_sender: Callable[[str, str], dict[str, Any]] | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Envia a previa do anuncio ao gestor e registra o envio."""
    cfg_settings = settings or get_settings()
    targets = _resolve_manager_phones(db, explicit_phone=approver_phone_e164)

    client, wuz_cfg = (None, None)
    if whatsapp_sender is None:
        client, wuz_cfg = build_whatsapp_sender(db, cfg_settings)
        if not targets and client is not None and wuz_cfg is not None and wuz_cfg.logged_in:
            owner_phone = extract_phone_from_jid(wuz_cfg.phone_jid)
            if owner_phone:
                targets = [(CONNECTED_DEFAULT, owner_phone)]

    results: list[dict[str, Any]] = []
    sent_count = 0
    preview = with_company_header(db, message, settings=cfg_settings)
    for name, phone in targets:
        message = addressed_to(preview, name)
        if whatsapp_sender is not None:
            res = whatsapp_sender(phone, message)
            ok = bool(res.get("ok", True))
            status_val = "sent" if ok else "failed"
            provider_val = str(res.get("provider") or "custom_whatsapp")
            ext_id = res.get("external_id")
            err_msg = res.get("error")
        elif client is not None and is_paced(cfg_settings):
            # Fica na fila: quem chamou faz o commit, e a previa sai na vez dela
            provider_val = getattr(client, "provider", "wuzapi")
            status_val, ext_id, err_msg = "pending_retry", None, None
        elif client is not None:
            provider_val = getattr(client, "provider", "wuzapi")
            try:
                res = client.send_text_message(phone=phone, body=message)
                data_obj = res.get("data") if isinstance(res.get("data"), dict) else res
                status_val = "sent"
                ext_id = data_obj.get("Id") or data_obj.get("id") or res.get("id")
                err_msg = None
            except Exception as exc:
                status_val = "failed"
                ext_id = None
                err_msg = redact_sensitive_text(str(exc))[:300]
        else:
            status_val = "logged_only"
            provider_val = "local_audit"
            ext_id = None
            err_msg = "WhatsApp não pareado; aprovação registrada apenas em auditoria local."

        if status_val == "sent":
            sent_count += 1
        db.add(
            NotificationDispatchLog(
                event_type="product_approval",
                department="Catalogo & Vitrine",
                reference_code=reference_code,
                recipient_name=name,
                recipient_phone=phone,
                message=message,
                provider=provider_val,
                status=status_val,
                external_id=str(ext_id) if ext_id else None,
                error_message=err_msg,
            )
        )
        results.append({"recipient": name, "phone": phone, "status": status_val, "error": err_msg})

    if not targets:
        db.add(
            NotificationDispatchLog(
                event_type="product_approval",
                department="Catalogo & Vitrine",
                reference_code=reference_code,
                recipient_name="Sem destinatário configurado",
                recipient_phone=None,
                message=message,
                provider="local_audit",
                status="logged_only",
            )
        )
    return {"sent_count": sent_count, "targets": results}


def _run_vision_and_copy(
    *,
    product: Product,
    original_img: ProductImage,
    raw_original_bytes: bytes,
    cfg: Settings,
    instructions: str | None,
    vision_provider: VisionProvider | None = None,
    copy_provider: CommercialCopyProvider | None = None,
) -> tuple[Any, Any]:
    """Executa etapas compartilhadas de Gemini Vision e Copy Comercial."""
    v_provider = vision_provider or GeminiVisionProvider(settings=cfg)
    vision_res = v_provider.analyze_image(
        image_bytes=raw_original_bytes,
        mime_type=original_img.mime_type,
        user_caption=instructions or product.name,
    )

    c_provider = copy_provider or GeminiCommercialCopyProvider(settings=cfg)
    category_name = product.category.name if product.category else None
    copy_res = c_provider.generate_copy(
        product_name=product.name,
        sku=product.sku,
        category_name=category_name,
        existing_description=product.description,
        vision=vision_res,
        manager_instructions=instructions,
    )
    return vision_res, copy_res


def _generate_studio_image_and_store(
    *,
    product: Product,
    original_img: ProductImage,
    raw_original_bytes: bytes,
    vision_res: Any,
    copy_res: Any,
    storage: ObjectStorage,
    cfg: Settings,
    style_hint: str,
    instructions: str | None,
    apply_generated_title: bool,
    custom_prompt: str | None = None,
    image_role_dir: str = "ai_generated",
    preferred_image_model: str | None = None,
    image_provider: ImageGeneratorProvider | None = None,
) -> tuple[Any, Any, str]:
    """Executa Nano Banana e grava imagem gerada em ObjectStorage."""
    i_provider = image_provider or build_image_generator_provider(
        cfg,
        preferred_model=preferred_image_model,
    )
    gen_img = i_provider.generate_product_studio_image(
        source_image_bytes=raw_original_bytes,
        source_mime_type=original_img.mime_type,
        product_name=copy_res.commercial_title if apply_generated_title else product.name,
        commercial_description=copy_res.commercial_description,
        visual_summary=vision_res.summary,
        style_hint=style_hint,
        instructions=instructions,
        custom_prompt=custom_prompt,
    )

    out_ext = _ext_for_mime(gen_img.mime_type)
    out_filename = sanitize_media_filename(f"{product.sku}-studio{out_ext}", out_ext)
    valid_mime, _ = _validate_image_bytes(out_filename, gen_img.image_bytes)
    stored_key = f"products/{product.id}/{image_role_dir}/{secrets.token_hex(6)}_{out_filename}"
    stored_obj = storage.put_bytes(stored_key, gen_img.image_bytes, content_type=valid_mime)
    return gen_img, stored_obj, valid_mime


@dataclass(frozen=True)
class _ShownImage:
    """Foto que fica na vitrine e de onde ela veio."""

    url: str
    key: str
    provider: str
    model: str


def _next_version_number(db: Session, product_id: int) -> int:
    last = db.scalar(
        select(func.max(ProductVersion.version_number)).where(ProductVersion.product_id == product_id)
    )
    return int(last or 0) + 1


def _delete_orphan(storage: ObjectStorage, key: str | None) -> None:
    """Apaga a foto gerada que ficou sem registro no banco. A original nunca passa por aqui."""
    if key is None:
        return
    try:
        storage.delete(key)
    except Exception:
        pass


def _show_generated_image(
    db: Session, product: Product, version: ProductVersion, generated: Any, stored: Any, mime_type: str
) -> _ShownImage:
    for image in product.images or []:
        image.is_primary = False
    db.add(
        ProductImage(
            product_id=product.id,
            version_id=version.id,
            role="ai_generated",
            storage_key=stored.key,
            public_url=stored.url,
            mime_type=mime_type,
            sha256=stored.sha256,
            is_primary=True,
            display_order=len(product.images or []),
        )
    )
    return _ShownImage(stored.url, stored.key, generated.provider, generated.model_name)


def _show_original_image(product: Product, original: ProductImage) -> _ShownImage:
    for image in product.images or []:
        image.is_primary = image.id == original.id
    return _ShownImage(
        original.public_url, original.storage_key, "client_original_image", "disabled_optional"
    )


def _apply_copy(
    product: Product,
    version: ProductVersion,
    *,
    vision: Any,
    copy: Any,
    shown: _ShownImage,
    official_price: Decimal,
    apply_generated_title: bool,
) -> None:
    """Leva o texto e a foto para o produto e guarda na versao de onde vieram."""
    if apply_generated_title and copy.commercial_title:
        product.name = copy.commercial_title
    product.description = copy.commercial_description
    product.image_url = shown.url
    product.price = official_price  # O preco e o do gestor, nunca o da IA
    product.draft_version_id = version.id
    version.snapshot_json = {
        **dict(version.snapshot_json or {}),
        **_build_version_snapshot(product),
        "vision_summary": vision.summary,
        "vision_colors": list(vision.colors),
        "vision_materials": list(vision.materials),
        "highlights": list(copy.highlights),
        "suggested_tags": list(copy.suggested_tags),
        "ai_image_key": shown.key,
        "ai_image_url": shown.url,
        "image_provider": shown.provider,
        "image_model": shown.model,
    }


def _ask_approval(
    db: Session,
    version: ProductVersion,
    *,
    image_url: str,
    actor_user: User | None,
    approver_phone_e164: str | None,
    source_channel: str,
    whatsapp_sender: Callable[[str, str], dict[str, Any]] | None,
    settings: Settings,
) -> tuple[Product, dict[str, Any]]:
    """Deixa a versao esperando e envia a previa ao gestor pelo WhatsApp."""
    version.state = "PENDING_APPROVAL"
    db.flush()
    approval = catalog_admin_service.submit_for_approval(
        db,
        product_id=version.product_id,
        actor_user=actor_user,
        approver_phone_e164=approver_phone_e164,
        source_channel=source_channel,
    )
    product = _load_product_full(db, version.product_id)
    message = format_approval_preview_message(
        product=product,
        version_number=version.version_number,
        approval_code=approval["approval_code"],
        ai_image_url=image_url,
        expires_at_iso=approval["expires_at"],
    )
    dispatch = dispatch_approval_preview_whatsapp(
        db,
        message=message,
        reference_code=approval["code_hint"],
        approver_phone_e164=approver_phone_e164,
        whatsapp_sender=whatsapp_sender,
        settings=settings,
    )
    return product, {
        "approval_id": approval["approval_id"],
        "code_hint": approval["code_hint"],
        "expires_at": approval["expires_at"],
        "preview_message": message,
        "whatsapp_dispatch": dispatch,
    }


def _publish_now(db: Session, product: Product, version: ProductVersion) -> tuple[Product, dict[str, Any]]:
    version.state = "PUBLISHED"
    product.workflow_status = "PUBLISHED"
    product.active_version_id = version.id
    db.flush()
    return _load_product_full(db, product.id), {
        "approval_id": None,
        "code_hint": None,
        "expires_at": None,
        "preview_message": "",
        "whatsapp_dispatch": {"sent_count": 0, "targets": []},
    }


def _record_pipeline_failure(
    db: Session,
    exc: Exception,
    *,
    product_id: int,
    version_id: int,
    was_published: bool,
    actor_user: User | None,
    source_channel: str,
) -> None:
    safe_err = redact_sensitive_text(str(exc)) or type(exc).__name__
    logger.warning(
        "AI product pipeline failed for product_id=%s version_id=%s: %s",
        product_id,
        version_id,
        safe_err,
    )
    version = db.get(ProductVersion, version_id)
    if version is not None:
        version.state = "FAILED"
        version.error_message = safe_err[:500]
        version.snapshot_json = {**dict(version.snapshot_json or {}), "error": safe_err[:500]}
    product = db.get(Product, product_id)
    if product is not None:
        # Preserva item ja PUBLISHED no ar; se nao estava publicado, sinaliza FAILED
        product.workflow_status = "PUBLISHED" if was_published else "FAILED"
    record_audit_log(
        db,
        action="product.ai_pipeline_failed",
        entity_type="product_version",
        entity_id=version_id,
        actor_user=actor_user,
        actor_channel=source_channel,
        after_data={"product_id": product_id, "error": safe_err[:500]},
    )
    db.commit()


def run_ai_product_pipeline(
    db: Session,
    *,
    product_id: int,
    storage: ObjectStorage,
    settings: Settings | None = None,
    actor_user: User | None = None,
    style_hint: str = "clean_studio",
    instructions: str | None = None,
    apply_generated_title: bool = True,
    approver_phone_e164: str | None = None,
    source_channel: str = "web_admin",
    require_approval: bool | None = None,
    vision_provider: VisionProvider | None = None,
    copy_provider: CommercialCopyProvider | None = None,
    image_provider: ImageGeneratorProvider | None = None,
    whatsapp_sender: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Prepara o anuncio de um produto a partir da foto.

    Titulo, descricao e imagem vem da IA. Preco e estoque ficam como o gestor definiu, e a
    foto original nunca e apagada. Se algo falhar no meio, o produto publicado continua no ar.
    """
    cfg = settings or get_settings()
    product = _load_product_full(db, product_id)
    if not product.is_active:
        raise DomainValidationError("Produto inativo não pode ser processado pelo pipeline de IA.")

    original_img = _resolve_original_image(product)
    was_published = product.workflow_status == "PUBLISHED"
    official_price = Decimal(product.price)
    version = ProductVersion(
        product_id=product.id,
        version_number=_next_version_number(db, product.id),
        state="PROCESSING",
        snapshot_json={
            **_build_version_snapshot(product),
            "style_hint": style_hint,
            "original_image_key": original_img.storage_key,
        },
        source_channel=source_channel,
        created_by_user_id=actor_user.id if actor_user else None,
    )
    db.add(version)
    product.workflow_status = "PROCESSING"
    db.commit()
    version_id = version.id

    preferred_img_model = (
        store_config_service.get_effective_gemini_image_model(db, settings=cfg)
        if image_provider is None
        else None
    )
    should_generate_image = (
        image_provider is not None or store_config_service.is_ai_image_generation_enabled(db)
    )
    stored_ai_key: str | None = None
    try:
        source = {
            "product": product,
            "original_img": original_img,
            "raw_original_bytes": storage.get_bytes(original_img.storage_key),
            "cfg": cfg,
            "instructions": instructions,
        }
        vision_res, copy_res = _run_vision_and_copy(
            **source, vision_provider=vision_provider, copy_provider=copy_provider
        )
        generated = None
        if should_generate_image:
            generated = _generate_studio_image_and_store(
                **source,
                vision_res=vision_res,
                copy_res=copy_res,
                storage=storage,
                style_hint=style_hint,
                apply_generated_title=apply_generated_title,
                image_role_dir="ai_generated",
                preferred_image_model=preferred_img_model,
                image_provider=image_provider,
            )
            stored_ai_key = generated[1].key

        product = _load_product_full(db, product_id)
        version = db.get(ProductVersion, version_id)
        assert version is not None
        shown = (
            _show_generated_image(db, product, version, *generated)
            if generated is not None
            else _show_original_image(product, original_img)
        )
        _apply_copy(
            product,
            version,
            vision=vision_res,
            copy=copy_res,
            shown=shown,
            official_price=official_price,
            apply_generated_title=apply_generated_title,
        )

        needs_approval = source_channel != "web_admin" if require_approval is None else require_approval
        if needs_approval:
            refreshed, outcome = _ask_approval(
                db,
                version,
                image_url=shown.url,
                actor_user=actor_user,
                approver_phone_e164=approver_phone_e164,
                source_channel=source_channel,
                whatsapp_sender=whatsapp_sender,
                settings=cfg,
            )
        else:
            refreshed, outcome = _publish_now(db, product, version)

        record_audit_log(
            db,
            action="product.ai_pipeline_completed",
            entity_type="product_version",
            entity_id=version.id,
            actor_user=actor_user,
            actor_channel=source_channel,
            after_data={
                "product_id": product.id,
                "version_id": version.id,
                "ai_image_url": shown.url,
                "code_hint": outcome["code_hint"],
                "whatsapp_sent_count": outcome["whatsapp_dispatch"]["sent_count"],
                "price_preserved": str(official_price),
                "workflow_status": refreshed.workflow_status,
                "processed_at": utc_now().isoformat(),
            },
        )
        db.commit()
        return {
            "product_id": product.id,
            "sku": product.sku,
            "version_id": version.id,
            "version_number": version.version_number,
            "workflow_status": refreshed.workflow_status,
            "official_price": str(official_price),
            "commercial_title": refreshed.name,
            "commercial_description": refreshed.description,
            "original_image_url": original_img.public_url,
            "ai_image_url": shown.url,
            **outcome,
        }
    except Exception as exc:
        db.rollback()
        _delete_orphan(storage, stored_ai_key)
        _record_pipeline_failure(
            db,
            exc,
            product_id=product_id,
            version_id=version_id,
            was_published=was_published,
            actor_user=actor_user,
            source_channel=source_channel,
        )
        raise


@dataclass(frozen=True)
class _PreviewImage:
    """Foto da previa. Sem foto gerada, o motivo fica em `status` e `warning`."""

    status: str
    warning: str | None = None
    generated: Any | None = None
    stored: Any | None = None
    mime_type: str | None = None


def _try_preview_image(product_id: int, *, allow_fallback: bool, **request: Any) -> _PreviewImage:
    """Gera a foto da previa. Com a cota do Gemini esgotada, a revisao segue so com o texto."""
    try:
        generated, stored, mime_type = _generate_studio_image_and_store(**request)
    except ExternalServiceError as exc:
        quota_exhausted = (exc.details or {}).get("status") == 429 or "429" in exc.message
        if not (allow_fallback and quota_exhausted):
            raise
        logger.warning(
            "Nano Banana image skipped for product_id=%s due to Gemini 429 quota; preserving copy & original image",
            product_id,
        )
        return _PreviewImage("quota_blocked", warning=exc.message)
    return _PreviewImage("generated", generated=generated, stored=stored, mime_type=mime_type)


def _save_review(
    db: Session, product: Product, preview: _PreviewImage, snapshot: dict[str, Any], actor_user: User | None
) -> tuple[ProductVersion, int | None]:
    """Grava a proposta esperando a decisao. O produto publicado nao muda."""
    version = ProductVersion(
        product_id=product.id,
        version_number=_next_version_number(db, product.id),
        state="PENDING_APPROVAL",
        source_channel="web_admin_ai_review",
        created_by_user_id=actor_user.id if actor_user else None,
        snapshot_json=snapshot,
    )
    db.add(version)
    db.flush()
    image_id: int | None = None
    if preview.stored is not None:
        image = ProductImage(
            product_id=product.id,
            version_id=version.id,
            role="preview",
            storage_key=preview.stored.key,
            public_url=preview.stored.url,
            mime_type=preview.mime_type,
            sha256=preview.stored.sha256,
            is_primary=False,
            display_order=len(product.images or []),
        )
        db.add(image)
        db.flush()
        image_id = image.id
    version.snapshot_json = {**snapshot, "proposed_image_id": image_id}
    return version, image_id


def run_product_ai_review(
    db: Session,
    *,
    product_id: int,
    storage: ObjectStorage,
    settings: Settings | None = None,
    actor_user: User | None = None,
    style_hint: str = "clean_studio",
    instructions: str | None = None,
    custom_prompt: str | None = None,
    generate_image: bool | None = None,
    allow_image_fallback_on_quota: bool = True,
    vision_provider: VisionProvider | None = None,
    copy_provider: CommercialCopyProvider | None = None,
    image_provider: ImageGeneratorProvider | None = None,
) -> dict[str, Any]:
    """Mostra como o anuncio ficaria, sem publicar. O gestor compara e decide."""
    cfg = settings or get_settings()
    product = _load_product_full(db, product_id)
    if not product.is_active:
        raise DomainValidationError("Produto inativo não pode receber revisão de IA.")

    original_img = _resolve_original_image(product)
    if generate_image:
        store_config_service.require_ai_images_enabled(db)
    should_generate_image = (
        store_config_service.is_ai_image_generation_enabled(db) and generate_image is not False
    )
    preferred_img_model = (
        store_config_service.get_effective_gemini_image_model(db, settings=cfg)
        if image_provider is None
        else cfg.gemini_image_model
    )

    source = {
        "product": product,
        "original_img": original_img,
        "raw_original_bytes": storage.get_bytes(original_img.storage_key),
        "cfg": cfg,
        "instructions": instructions,
    }
    vision_res, copy_res = _run_vision_and_copy(
        **source, vision_provider=vision_provider, copy_provider=copy_provider
    )
    preview = _PreviewImage("disabled_optional")
    image_model, image_provider_name = "disabled_optional", "client_original_image"
    if should_generate_image:
        preview = _try_preview_image(
            product_id,
            allow_fallback=allow_image_fallback_on_quota,
            **source,
            vision_res=vision_res,
            copy_res=copy_res,
            storage=storage,
            style_hint=style_hint,
            apply_generated_title=True,
            custom_prompt=custom_prompt,
            image_role_dir="preview",
            preferred_image_model=preferred_img_model,
            image_provider=image_provider,
        )
        image_model = cfg.ai_image_model or preferred_img_model
        image_provider_name = "original_preserved_on_429"
    prompt_used = custom_prompt or instructions or style_hint
    if preview.generated:
        prompt_used = preview.generated.prompt_used
        image_model = preview.generated.model_name
        image_provider_name = preview.generated.provider

    try:
        # Estes campos vao iguais para a versao gravada e para a tela
        before = {
            "original_image_url": original_img.public_url,
            "official_price": str(Decimal(product.price)),
            "quantity_available": product.inventory.sellable_quantity if product.inventory else 0,
            "category_name": product.category.name if product.category else None,
        }
        proposal = {
            "proposed_title": copy_res.commercial_title,
            "proposed_description": copy_res.commercial_description,
            "proposed_image_url": preview.stored.url if preview.stored else original_img.public_url,
            "highlights": list(copy_res.highlights),
            "suggested_tags": list(copy_res.suggested_tags),
            "vision_summary": vision_res.summary,
            "prompt_used": prompt_used,
            "image_model": image_model,
            "image_generation_status": preview.status,
            "image_warning": preview.warning,
        }
        snapshot = {
            "review_mode": "admin_ai_review",
            "sku": product.sku,
            "original_name": product.name,
            "original_description": product.description,
            "original_image_key": original_img.storage_key,
            **before,
            **proposal,
            "proposed_image_key": preview.stored.key if preview.stored else None,
            "style_hint": style_hint,
            "instructions": instructions,
            "custom_prompt": custom_prompt,
            "image_provider": image_provider_name,
        }
        version, image_id = _save_review(db, product, preview, snapshot, actor_user)
        record_audit_log(
            db,
            action="product.ai_review_generated",
            entity_type="product_version",
            entity_id=version.id,
            actor_user=actor_user,
            actor_channel="web_admin",
            after_data={
                "product_id": product.id,
                "version_id": version.id,
                "proposed_image_url": proposal["proposed_image_url"],
                "image_generation_status": preview.status,
                "price_preserved": before["official_price"],
                "stock_preserved": before["quantity_available"],
            },
        )
        db.commit()
        return {
            "product_id": product.id,
            "sku": product.sku,
            "workflow_status": product.workflow_status,
            "version_id": version.id,
            "version_number": version.version_number,
            "original_title": product.name,
            "original_description": product.description,
            **before,
            **proposal,
            "proposed_image_id": image_id,
        }
    except Exception:
        db.rollback()
        _delete_orphan(storage, preview.stored.key if preview.stored else None)
        raise


def approve_product_ai_review(
    db: Session,
    *,
    product_id: int,
    version_id: int,
    actor_user: User | None = None,
    apply_title: bool = True,
    apply_description: bool = True,
    apply_image: bool = True,
    override_title: str | None = None,
    override_description: str | None = None,
    publish: bool = True,
) -> dict[str, Any]:
    """Publica a previa aprovada. Preco, SKU e estoque nao mudam."""
    product = _load_product_full(db, product_id)
    version = db.get(ProductVersion, version_id)
    if version is None or version.product_id != product.id:
        raise DomainValidationError("Versão de revisão não encontrada para este produto.")
    if version.state not in {"PENDING_APPROVAL", "DRAFT"}:
        raise DomainValidationError(f"Esta proposta já foi finalizada no estado '{version.state}'.")

    snap = dict(version.snapshot_json or {})
    before = {
        "name": product.name,
        "description": product.description,
        "image_url": product.image_url,
        "workflow_status": product.workflow_status,
    }
    official_price = Decimal(product.price)

    if apply_title:
        next_title = (override_title or snap.get("proposed_title") or product.name).strip()
        if len(next_title) < 2:
            raise DomainValidationError("Título aprovado precisa ter ao menos 2 caracteres.")
        product.name = next_title[:200]

    if apply_description:
        next_desc = (override_description or snap.get("proposed_description") or product.description).strip()
        if len(next_desc) < 2:
            raise DomainValidationError("Descrição aprovada precisa ter ao menos 2 caracteres.")
        product.description = next_desc[:4000]

    if apply_image:
        preview_img_id = snap.get("proposed_image_id")
        preview_img = db.get(ProductImage, int(preview_img_id)) if preview_img_id else None
        if preview_img is not None and preview_img.product_id == product.id:
            for existing_img in product.images or []:
                existing_img.is_primary = False
            preview_img.role = "ai_generated"
            preview_img.is_primary = True
            product.image_url = preview_img.public_url

    if not product.image_url and (product.images or []):
        fallback_orig = next(
            (img for img in product.images if img.role == "original"),
            product.images[0],
        )
        for existing_img in product.images or []:
            existing_img.is_primary = existing_img.id == fallback_orig.id
        product.image_url = fallback_orig.public_url

    product.price = official_price  # Se o preco mudou no caminho, volta
    version.state = "PUBLISHED" if publish else "APPROVED"
    if publish:
        product.workflow_status = "PUBLISHED"
        product.active_version_id = version.id

    record_audit_log(
        db,
        action="product.ai_review_approved",
        entity_type="product_version",
        entity_id=version.id,
        actor_user=actor_user,
        actor_channel="web_admin",
        before_data=before,
        after_data={
            "name": product.name,
            "image_url": product.image_url,
            "workflow_status": product.workflow_status,
            "price_preserved": str(official_price),
        },
    )
    db.commit()
    return catalog_admin_service.serialize_product(_load_product_full(db, product.id)).model_dump(mode="json")


def reject_product_ai_review(
    db: Session,
    *,
    product_id: int,
    version_id: int,
    reason: str | None = None,
    actor_user: User | None = None,
) -> dict[str, Any]:
    """Rejeita proposta de IA sem alterar dados originais do produto."""
    product = _load_product_full(db, product_id)
    version = db.get(ProductVersion, version_id)
    if version is None or version.product_id != product.id:
        raise DomainValidationError("Versão de revisão não encontrada para este produto.")
    if version.state not in {"PENDING_APPROVAL", "DRAFT"}:
        raise DomainValidationError(f"Esta proposta já foi encerrada ({version.state}).")

    version.state = "REJECTED"
    version.snapshot_json = {
        **dict(version.snapshot_json or {}),
        "rejection_reason": (reason or "Rejeitado pelo administrador na revisão").strip()[:300],
    }
    record_audit_log(
        db,
        action="product.ai_review_rejected",
        entity_type="product_version",
        entity_id=version.id,
        actor_user=actor_user,
        actor_channel="web_admin",
        after_data={"product_id": product.id, "reason": version.snapshot_json["rejection_reason"]},
    )
    db.commit()
    return {
        "product_id": product.id,
        "version_id": version.id,
        "state": version.state,
        "workflow_status": product.workflow_status,
    }
