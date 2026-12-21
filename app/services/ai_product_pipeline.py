"""Pipeline de AI Product Manager: Vision -> Copy -> Nano Banana -> Versao -> Aprovacao WhatsApp."""

from __future__ import annotations

import logging
import secrets
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.ai.image_generation import (
    GeminiNanoBananaImageProvider,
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
from app.services.staff_notifications import extract_phone_from_jid
from app.services.wuzapi_service import build_wuzapi_client_from_db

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
            "APROVACAO DE CATALOGO - ALPHATRIX",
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
            (f"Gestor ({b.channel})", str(b.external_id_e164))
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
    """Despacha previa para o gestor via sender injetado ou Wuzapi, registrando DispatchLog."""
    cfg_settings = settings or get_settings()
    targets = _resolve_manager_phones(db, explicit_phone=approver_phone_e164)

    client, wuz_cfg = (None, None)
    meta_adapter = None
    if whatsapp_sender is None:
        if (
            cfg_settings.whatsapp_provider == "meta_cloud"
            and cfg_settings.meta_whatsapp_token
            and cfg_settings.meta_whatsapp_phone_number_id
        ):
            from app.core.channels.whatsapp_cloud import MetaWhatsAppCloudAdapter

            meta_adapter = MetaWhatsAppCloudAdapter(settings=cfg_settings)
        client, wuz_cfg = build_wuzapi_client_from_db(db, cfg_settings)
        if not targets and client is not None and wuz_cfg is not None and wuz_cfg.logged_in:
            owner_phone = extract_phone_from_jid(wuz_cfg.phone_jid)
            if owner_phone:
                targets = [("WhatsApp conectado da loja", owner_phone)]

    results: list[dict[str, Any]] = []
    sent_count = 0
    for name, phone in targets:
        if whatsapp_sender is not None:
            res = whatsapp_sender(phone, message)
            ok = bool(res.get("ok", True))
            status_val = "sent" if ok else "failed"
            provider_val = str(res.get("provider") or "custom_whatsapp")
            ext_id = res.get("external_id")
            err_msg = res.get("error")
        elif meta_adapter is not None:
            provider_val = "meta_whatsapp"
            try:
                res = meta_adapter.send_text_message(to_recipient=phone, body=message)
                status_val = "sent"
                ext_id = res.get("external_id")
                err_msg = None
            except Exception as exc:
                status_val = "failed"
                ext_id = None
                err_msg = redact_sensitive_text(str(exc))[:300]
        elif client is not None:
            provider_val = "wuzapi"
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
    i_provider = image_provider or GeminiNanoBananaImageProvider(
        settings=cfg,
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


def _generate_vision_copy_and_studio_image(
    *,
    product: Product,
    original_img: ProductImage,
    raw_original_bytes: bytes,
    storage: ObjectStorage,
    cfg: Settings,
    style_hint: str,
    instructions: str | None,
    apply_generated_title: bool,
    custom_prompt: str | None = None,
    image_role_dir: str = "ai_generated",
    preferred_image_model: str | None = None,
    vision_provider: VisionProvider | None = None,
    copy_provider: CommercialCopyProvider | None = None,
    image_provider: ImageGeneratorProvider | None = None,
) -> tuple[Any, Any, Any, Any, str]:
    """Executa Vision -> Copy -> Nano Banana e salva o arquivo em ObjectStorage."""
    vision_res, copy_res = _run_vision_and_copy(
        product=product,
        original_img=original_img,
        raw_original_bytes=raw_original_bytes,
        cfg=cfg,
        instructions=instructions,
        vision_provider=vision_provider,
        copy_provider=copy_provider,
    )
    gen_img, stored_obj, valid_mime = _generate_studio_image_and_store(
        product=product,
        original_img=original_img,
        raw_original_bytes=raw_original_bytes,
        vision_res=vision_res,
        copy_res=copy_res,
        storage=storage,
        cfg=cfg,
        style_hint=style_hint,
        instructions=instructions,
        apply_generated_title=apply_generated_title,
        custom_prompt=custom_prompt,
        image_role_dir=image_role_dir,
        preferred_image_model=preferred_image_model,
        image_provider=image_provider,
    )
    return vision_res, copy_res, gen_img, stored_obj, valid_mime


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
    """Executa o fluxo completo de 9 etapas preservando imagem original, preco e estoque."""
    cfg = settings or get_settings()
    product = _load_product_full(db, product_id)
    if not product.is_active:
        raise DomainValidationError("Produto inativo não pode ser processado pelo pipeline de IA.")

    original_img = _resolve_original_image(product)
    prev_status = product.workflow_status
    official_price = Decimal(product.price)

    current_max_ver = int(
        db.scalar(
            select(func.max(ProductVersion.version_number)).where(
                ProductVersion.product_id == product.id
            )
        )
        or 0
    )
    version = ProductVersion(
        product_id=product.id,
        version_number=current_max_ver + 1,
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
        image_provider is not None
        or store_config_service.is_ai_image_generation_enabled(db)
    )
    stored_ai_key: str | None = None
    try:
        raw_original_bytes = storage.get_bytes(original_img.storage_key)
        if should_generate_image:
            vision_res, copy_res, gen_img, stored_ai, valid_mime = _generate_vision_copy_and_studio_image(
                product=product,
                original_img=original_img,
                raw_original_bytes=raw_original_bytes,
                storage=storage,
                cfg=cfg,
                style_hint=style_hint,
                instructions=instructions,
                apply_generated_title=apply_generated_title,
                image_role_dir="ai_generated",
                preferred_image_model=preferred_img_model,
                vision_provider=vision_provider,
                copy_provider=copy_provider,
                image_provider=image_provider,
            )
            stored_ai_key = stored_ai.key
        else:
            vision_res, copy_res = _run_vision_and_copy(
                product=product,
                original_img=original_img,
                raw_original_bytes=raw_original_bytes,
                cfg=cfg,
                instructions=instructions,
                vision_provider=vision_provider,
                copy_provider=copy_provider,
            )
            gen_img = None
            stored_ai = None
            valid_mime = None

        product = _load_product_full(db, product_id)
        version = db.get(ProductVersion, version_id)
        assert version is not None

        if stored_ai is not None and valid_mime is not None and gen_img is not None:
            for existing_img in product.images or []:
                existing_img.is_primary = False

            ai_img_row = ProductImage(
                product_id=product.id,
                version_id=version.id,
                role="ai_generated",
                storage_key=stored_ai.key,
                public_url=stored_ai.url,
                mime_type=valid_mime,
                sha256=stored_ai.sha256,
                is_primary=True,
                display_order=len(product.images or []),
            )
            db.add(ai_img_row)
            active_image_url = stored_ai.url
            active_image_key = stored_ai.key
            active_img_provider = gen_img.provider
            active_img_model = gen_img.model_name
        else:
            for existing_img in product.images or []:
                existing_img.is_primary = existing_img.id == original_img.id
            active_image_url = original_img.public_url
            active_image_key = original_img.storage_key
            active_img_provider = "client_original_image"
            active_img_model = "disabled_optional"

        if apply_generated_title and copy_res.commercial_title:
            product.name = copy_res.commercial_title
        product.description = copy_res.commercial_description
        product.image_url = active_image_url
        product.price = official_price  # Preserva preco oficial autoritativo do SQL
        product.draft_version_id = version.id

        version.snapshot_json = {
            **dict(version.snapshot_json or {}),
            **_build_version_snapshot(product),
            "vision_summary": vision_res.summary,
            "vision_colors": list(vision_res.colors),
            "vision_materials": list(vision_res.materials),
            "highlights": list(copy_res.highlights),
            "suggested_tags": list(copy_res.suggested_tags),
            "ai_image_key": active_image_key,
            "ai_image_url": active_image_url,
            "image_provider": active_img_provider,
            "image_model": active_img_model,
        }
        needs_approval = (
            (source_channel != "web_admin") if require_approval is None else bool(require_approval)
        )
        if needs_approval:
            version.state = "PENDING_APPROVAL"
            db.flush()

            approval = catalog_admin_service.submit_for_approval(
                db,
                product_id=product.id,
                actor_user=actor_user,
                approver_phone_e164=approver_phone_e164,
                source_channel=source_channel,
            )

            refreshed = _load_product_full(db, product_id)
            preview_message = format_approval_preview_message(
                product=refreshed,
                version_number=version.version_number,
                approval_code=approval["approval_code"],
                ai_image_url=active_image_url,
                expires_at_iso=approval["expires_at"],
            )
            dispatch_res = dispatch_approval_preview_whatsapp(
                db,
                message=preview_message,
                reference_code=approval["code_hint"],
                approver_phone_e164=approver_phone_e164,
                whatsapp_sender=whatsapp_sender,
                settings=cfg,
            )
        else:
            version.state = "PUBLISHED"
            product.workflow_status = "PUBLISHED"
            product.active_version_id = version.id
            db.flush()
            refreshed = _load_product_full(db, product_id)
            approval = {"approval_id": None, "code_hint": None, "expires_at": None}
            preview_message = ""
            dispatch_res = {"sent_count": 0, "targets": []}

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
                "ai_image_url": active_image_url,
                "code_hint": approval["code_hint"],
                "whatsapp_sent_count": dispatch_res["sent_count"],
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
            "ai_image_url": active_image_url,
            "approval_id": approval["approval_id"],
            "code_hint": approval["code_hint"],
            "expires_at": approval["expires_at"],
            "preview_message": preview_message,
            "whatsapp_dispatch": dispatch_res,
        }
    except Exception as exc:
        db.rollback()
        safe_err = redact_sensitive_text(str(exc)) or type(exc).__name__
        logger.warning(
            "AI product pipeline failed for product_id=%s version_id=%s: %s",
            product_id,
            version_id,
            safe_err,
        )
        # Se a imagem recem gerada chegou ao ObjectStorage antes da falha de banco, limpa orfao sem tocar na original
        if stored_ai_key:
            try:
                storage.delete(stored_ai_key)
            except Exception:
                pass
        failed_ver = db.get(ProductVersion, version_id)
        if failed_ver is not None:
            failed_ver.state = "FAILED"
            failed_ver.error_message = safe_err[:500]
            failed_ver.snapshot_json = {
                **dict(failed_ver.snapshot_json or {}),
                "error": safe_err[:500],
            }
        safe_product = db.get(Product, product_id)
        if safe_product is not None:
            # Preserva item ja PUBLISHED no ar; se nao estava publicado, sinaliza FAILED
            safe_product.workflow_status = "PUBLISHED" if prev_status == "PUBLISHED" else "FAILED"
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
        raise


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
    """Gera previa inteligente de titulo e descricao com Gemini (imagem por IA e opcional)."""
    cfg = settings or get_settings()
    product = _load_product_full(db, product_id)
    if not product.is_active:
        raise DomainValidationError("Produto inativo não pode receber revisão de IA.")

    original_img = _resolve_original_image(product)
    official_price = Decimal(product.price)
    sellable_qty = product.inventory.sellable_quantity if product.inventory else 0
    should_generate_image = (
        store_config_service.is_ai_image_generation_enabled(db)
        if generate_image is None
        else bool(generate_image)
    )
    preferred_img_model = (
        store_config_service.get_effective_gemini_image_model(db, settings=cfg)
        if image_provider is None
        else cfg.gemini_image_model
    )

    raw_original_bytes = storage.get_bytes(original_img.storage_key)
    vision_res, copy_res = _run_vision_and_copy(
        product=product,
        original_img=original_img,
        raw_original_bytes=raw_original_bytes,
        cfg=cfg,
        instructions=instructions,
        vision_provider=vision_provider,
        copy_provider=copy_provider,
    )

    gen_img: Any | None = None
    stored_preview: Any | None = None
    valid_mime: str | None = None
    image_generation_status = "disabled_optional"
    image_warning: str | None = None

    if should_generate_image:
        image_generation_status = "generated"
        try:
            gen_img, stored_preview, valid_mime = _generate_studio_image_and_store(
                product=product,
                original_img=original_img,
                raw_original_bytes=raw_original_bytes,
                vision_res=vision_res,
                copy_res=copy_res,
                storage=storage,
                cfg=cfg,
                style_hint=style_hint,
                instructions=instructions,
                apply_generated_title=True,
                custom_prompt=custom_prompt,
                image_role_dir="preview",
                preferred_image_model=preferred_img_model,
                image_provider=image_provider,
            )
        except ExternalServiceError as img_exc:
            details = img_exc.details or {}
            is_quota_issue = details.get("status") == 429 or "429" in img_exc.message
            if not (allow_image_fallback_on_quota and is_quota_issue):
                raise
            image_generation_status = "quota_blocked"
            image_warning = img_exc.message
            logger.warning(
                "Nano Banana image skipped for product_id=%s due to Gemini 429 quota; preserving copy & original image",
                product_id,
            )

    proposed_image_url = stored_preview.url if stored_preview else original_img.public_url
    prompt_used = gen_img.prompt_used if gen_img else (custom_prompt or instructions or style_hint)
    image_model_used = (
        gen_img.model_name
        if gen_img
        else (preferred_img_model if should_generate_image else "disabled_optional")
    )
    image_provider_used = (
        gen_img.provider
        if gen_img
        else ("original_preserved_on_429" if should_generate_image else "client_original_image")
    )

    try:
        max_ver = int(
            db.scalar(
                select(func.max(ProductVersion.version_number)).where(
                    ProductVersion.product_id == product.id
                )
            )
            or 0
        )
        version = ProductVersion(
            product_id=product.id,
            version_number=max_ver + 1,
            state="PENDING_APPROVAL",
            source_channel="web_admin_ai_review",
            created_by_user_id=actor_user.id if actor_user else None,
            snapshot_json={
                "review_mode": "admin_ai_review",
                "sku": product.sku,
                "category_name": product.category.name if product.category else None,
                "original_name": product.name,
                "original_description": product.description,
                "original_image_url": original_img.public_url,
                "original_image_key": original_img.storage_key,
                "official_price": str(official_price),
                "quantity_available": sellable_qty,
                "proposed_title": copy_res.commercial_title,
                "proposed_description": copy_res.commercial_description,
                "proposed_image_url": proposed_image_url,
                "proposed_image_key": stored_preview.key if stored_preview else None,
                "highlights": list(copy_res.highlights),
                "suggested_tags": list(copy_res.suggested_tags),
                "vision_summary": vision_res.summary,
                "style_hint": style_hint,
                "instructions": instructions,
                "custom_prompt": custom_prompt,
                "prompt_used": prompt_used,
                "image_provider": image_provider_used,
                "image_model": image_model_used,
                "image_generation_status": image_generation_status,
                "image_warning": image_warning,
            },
        )
        db.add(version)
        db.flush()

        preview_row: ProductImage | None = None
        if stored_preview is not None and valid_mime is not None:
            preview_row = ProductImage(
                product_id=product.id,
                version_id=version.id,
                role="preview",
                storage_key=stored_preview.key,
                public_url=stored_preview.url,
                mime_type=valid_mime,
                sha256=stored_preview.sha256,
                is_primary=False,
                display_order=len(product.images or []),
            )
            db.add(preview_row)
            db.flush()

        version.snapshot_json = {
            **dict(version.snapshot_json or {}),
            "proposed_image_id": preview_row.id if preview_row else None,
        }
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
                "proposed_image_url": proposed_image_url,
                "image_generation_status": image_generation_status,
                "price_preserved": str(official_price),
                "stock_preserved": sellable_qty,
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
            "original_image_url": original_img.public_url,
            "official_price": str(official_price),
            "quantity_available": sellable_qty,
            "category_name": product.category.name if product.category else None,
            "proposed_title": copy_res.commercial_title,
            "proposed_description": copy_res.commercial_description,
            "proposed_image_url": proposed_image_url,
            "proposed_image_id": preview_row.id if preview_row else None,
            "image_generation_status": image_generation_status,
            "image_warning": image_warning,
            "highlights": list(copy_res.highlights),
            "suggested_tags": list(copy_res.suggested_tags),
            "vision_summary": vision_res.summary,
            "prompt_used": prompt_used,
            "image_model": image_model_used,
        }
    except Exception:
        db.rollback()
        if stored_preview is not None:
            try:
                storage.delete(stored_preview.key)
            except Exception:
                pass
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
    """Aprova a previa inteligente do administrador, preserva preco/SKU/estoque e publica."""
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

    product.price = official_price  # Garantia explicita contra mutacao de preco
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
