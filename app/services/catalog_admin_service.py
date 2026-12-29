"""Produtos pelo painel: cadastro, vitrine, versoes e aprovacoes."""

from __future__ import annotations

import re
import secrets
import threading
import unicodedata
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.audit import record_audit_log
from app.core.storage.base import ObjectStorage
from app.database.base import utc_now
from app.database.models import (
    ApprovalRequest,
    AuditLog,
    Category,
    Inventory,
    Product,
    ProductAttribute,
    ProductImage,
    ProductPrice,
    ProductVariant,
    ProductVersion,
    StoreSettings,
    User,
)
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.multimodal.capabilities import ALLOWED_IMAGE_EXTENSIONS, sanitize_media_filename
from app.services.catalog_service import serialize_product
from app.services.security import hash_password, verify_password
from app.services.store_config_service import get_store_settings_snapshot

_IMAGE_EXTENSION_SIGNATURES = {
    ".png": b"\x89PNG\r\n\x1a\n",
    ".jpg": b"\xff\xd8\xff",
    ".jpeg": b"\xff\xd8\xff",
}
_SHOWCASE_LOCK = threading.RLock()


def _slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    return slug or f"item-{secrets.token_hex(3)}"


def _validate_image_bytes(filename: str, content: bytes) -> tuple[str, str]:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise DomainValidationError(
            "Formato de imagem não suportado. Envie PNG, JPG ou WEBP.",
            details={"allowed": sorted(ALLOWED_IMAGE_EXTENSIONS.keys())},
        )
    if ext == ".webp":
        valid = len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    else:
        valid = content.startswith(_IMAGE_EXTENSION_SIGNATURES[ext])
    if not valid:
        raise DomainValidationError("O arquivo enviado não corresponde a uma imagem válida.")
    return ALLOWED_IMAGE_EXTENSIONS[ext], ext


def _load_product_full(db: Session, product_id: int) -> Product:
    product = db.scalar(
        select(Product)
        .options(
            joinedload(Product.category),
            joinedload(Product.inventory),
            selectinload(Product.variants).selectinload(ProductVariant.attributes),
            selectinload(Product.attributes),
            selectinload(Product.images),
            selectinload(Product.prices),
            selectinload(Product.versions),
        )
        .where(Product.id == product_id)
        .execution_options(populate_existing=True)
    )
    if product is None:
        raise ResourceNotFoundError(f"Produto {product_id} não encontrado.")
    return product


def _supersede_pending_approvals(db: Session, product: Product) -> int:
    rows = db.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.product_id == product.id,
            ApprovalRequest.state.in_(("PENDING_APPROVAL", "APPROVED")),
        )
    ).all()
    count = 0
    for row in rows:
        row.state = "SUPERSEDED"
        row.decision_notes = "Invalidada automaticamente após alteração do produto."
        count += 1
    return count


def _build_version_snapshot(product: Product) -> dict[str, Any]:
    return {
        "sku": product.sku,
        "name": product.name,
        "description": product.description,
        "price": str(product.price),
        "category_id": product.category_id,
        "image_url": product.image_url,
        "specifications": product.specifications_json or {},
        "variants": [
            {
                "sku": v.sku,
                "title": v.title,
                "price_override": str(v.price_override) if v.price_override is not None else None,
                "stock_available": v.stock_available,
            }
            for v in (product.variants or [])
            if v.is_active
        ],
        "attributes": [
            {"key": a.attribute_key, "value": a.attribute_value, "unit": a.unit}
            for a in (product.attributes or [])
        ],
    }


def _create_product_version(
    db: Session,
    product: Product,
    *,
    state: str = "DRAFT",
    source_channel: str = "web_admin",
    actor_user: User | None = None,
) -> ProductVersion:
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
        state=state,
        snapshot_json=_build_version_snapshot(product),
        source_channel=source_channel,
        created_by_user_id=actor_user.id if actor_user else None,
    )
    db.add(version)
    db.flush()
    product.draft_version_id = version.id
    return version


def _sync_variants_and_inventory(
    db: Session,
    product: Product,
    *,
    variants_data: list[dict[str, Any]],
) -> None:
    for existing_var in list(product.variants or []):
        db.delete(existing_var)
    db.flush()

    total_avail = 0
    for idx, item in enumerate(variants_data):
        sku = str(item.get("sku") or f"{product.sku}-V{idx+1}").strip().upper()
        title = str(item.get("title") or "").strip()
        if not title:
            raise DomainValidationError("Cada variante precisa informar um título (ex.: Preto / 42).")
        avail = max(0, int(item.get("stock_available", 0)))
        override_raw = item.get("price_override")
        override = Decimal(str(override_raw)) if override_raw is not None else None
        if override is not None:
            _check_price(override, label="Preço da variante")
        variant = ProductVariant(
            product_id=product.id,
            sku=sku,
            title=title[:160],
            barcode=str(item["barcode"]).strip()[:64] if item.get("barcode") else None,
            price_override=override,
            stock_available=avail,
            stock_reserved=0,
            is_active=True,
            display_order=idx,
        )
        db.add(variant)
        total_avail += avail

    _check_stock(total_avail)
    product.has_variants = bool(variants_data)
    if product.inventory is not None and variants_data:
        _write_stock(db, product, sellable=total_avail)


def _sync_attributes(
    db: Session,
    product: Product,
    *,
    attributes_data: list[dict[str, Any]],
) -> None:
    for existing in list(product.attributes or []):
        if existing.variant_id is None:
            db.delete(existing)
    db.flush()
    for item in attributes_data:
        key = str(item.get("key") or item.get("attribute_key") or "").strip()[:64]
        val = str(item.get("value") or item.get("attribute_value") or "").strip()[:160]
        if key and val:
            db.add(
                ProductAttribute(
                    product_id=product.id,
                    attribute_key=key,
                    attribute_value=val,
                    unit=str(item["unit"]).strip()[:32] if item.get("unit") else None,
                )
            )


def list_admin_catalog(
    db: Session,
    *,
    include_inactive: bool = False,
    status_filter: str | None = None,
    search: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Lista o catalogo para o Website Manager com filtro e paginacao em SQL."""
    base_stmt = select(Product)
    if not include_inactive:
        base_stmt = base_stmt.where(Product.is_active.is_(True))
    if status_filter:
        base_stmt = base_stmt.where(Product.workflow_status == status_filter.strip().upper())
    if search and search.strip():
        pat = f"%{search.strip()}%"
        base_stmt = base_stmt.where(
            or_(
                Product.name.ilike(pat),
                Product.sku.ilike(pat),
                Product.description.ilike(pat),
            )
        )

    total = int(db.scalar(base_stmt.with_only_columns(func.count(Product.id))) or 0)
    safe_limit = max(1, min(limit, 500))
    safe_offset = max(0, offset)
    stmt = (
        base_stmt.options(
            joinedload(Product.category),
            joinedload(Product.inventory),
            selectinload(Product.variants),
            selectinload(Product.attributes),
            selectinload(Product.images),
        )
        .order_by(Product.is_featured.desc(), Product.showcase_position.asc().nullslast(), Product.id.desc())
        .offset(safe_offset)
        .limit(safe_limit)
    )
    products = db.scalars(stmt).unique().all()

    store_cfg = get_store_settings_snapshot(db)
    showcase_limit = int(store_cfg["showcase_limit"])
    featured_count = int(
        db.scalar(
            select(func.count(Product.id)).where(
                Product.is_active.is_(True),
                Product.workflow_status == "PUBLISHED",
                Product.is_featured.is_(True),
            )
        )
        or 0
    )
    return {
        "total": total,
        "showcase_count": featured_count,
        "showcase_limit": showcase_limit,
        "items": [serialize_product(p).model_dump(mode="json") for p in products],
    }


def create_category(
    db: Session,
    *,
    name: str,
    description: str | None = None,
    parent_id: int | None = None,
    display_order: int = 0,
    actor_user: User | None = None,
) -> dict[str, Any]:
    cleaned_name = name.strip()
    if len(cleaned_name) < 2:
        raise DomainValidationError("Nome da categoria precisa ter ao menos 2 caracteres.")
    slug = _slugify(cleaned_name)
    if db.scalar(select(Category.id).where((Category.slug == slug) | (Category.name == cleaned_name))):
        raise DomainValidationError("Já existe categoria com este nome ou slug.")

    cat = Category(
        name=cleaned_name[:120],
        slug=slug[:140],
        description=description.strip() if description else None,
        parent_id=parent_id,
        display_order=int(display_order),
        is_active=True,
    )
    db.add(cat)
    db.flush()
    record_audit_log(
        db,
        action="category.created",
        entity_type="category",
        entity_id=cat.id,
        actor_user=actor_user,
        after_data={"name": cat.name, "slug": cat.slug},
    )
    db.commit()
    db.refresh(cat)
    return {
        "id": cat.id,
        "name": cat.name,
        "slug": cat.slug,
        "description": cat.description,
        "parent_id": cat.parent_id,
        "display_order": cat.display_order,
    }


MAX_PRICE = Decimal("999999.99")
MAX_STOCK = 1_000_000


def _check_price(price: Decimal, *, label: str = "Preço") -> None:
    if price < Decimal("0"):
        raise DomainValidationError(f"{label} não pode ser negativo.")
    if price > MAX_PRICE:
        raise DomainValidationError(f"{label} alto demais. O máximo é R$ 999.999,99.")
    if price != price.quantize(Decimal("0.01")):
        raise DomainValidationError(f"{label} aceita no máximo 2 casas depois da vírgula.")


def _check_stock(quantity: int) -> None:
    if quantity < 0:
        raise DomainValidationError("Quantidade em estoque não pode ser negativa.")
    if quantity > MAX_STOCK:
        raise DomainValidationError("Estoque alto demais. O máximo é 1.000.000 de unidades por produto.")


def _set_on_request(product: Product, on: bool | None, days: str | None) -> None:
    """Liga ou desliga a venda sob encomenda. O que vier None fica como esta."""
    if on is not None:
        product.on_request = on
    if days is not None:
        product.on_request_days = " ".join(days.split())[:60] or None


def _write_stock(
    db: Session, product: Product, *, sellable: int | None = None, change: int | None = None
) -> None:
    """Grava o estoque para venda em um comando so, sem apagar vendas nem reservas simultaneas.

    `change` soma ou tira unidades do saldo que estiver no banco agora; `sellable` define o saldo.
    """
    if change is not None:
        total = Inventory.quantity_available + change
    else:
        _check_stock(int(sellable or 0))
        total = Inventory.quantity_reserved + int(sellable or 0)
    result = db.execute(
        update(Inventory)
        .where(
            Inventory.product_id == product.id,
            total >= Inventory.quantity_reserved,
            total <= MAX_STOCK,
        )
        .values(quantity_available=total)
        .execution_options(synchronize_session=False)
    )
    db.refresh(product.inventory)
    if result.rowcount != 1:
        if change is None or change > 0:
            _check_stock(MAX_STOCK + 1)
        now = product.inventory.sellable_quantity
        raise DomainValidationError(
            f"O estoque mudou enquanto a tela estava aberta. Agora há {now} unidade(s) para vender. "
            "Confira o número e salve de novo.",
            details={"sellable_quantity": now},
        )


def create_product(
    db: Session,
    *,
    name: str,
    sku: str,
    category_id: int,
    price: Decimal,
    description: str,
    quantity_available: int = 0,
    specifications: dict[str, Any] | None = None,
    attributes: list[dict[str, Any]] | None = None,
    variants: list[dict[str, Any]] | None = None,
    source_channel: str = "web_admin",
    actor_user: User | None = None,
    publish_immediately: bool | None = None,
    on_request: bool | None = None,
    on_request_days: str | None = None,
) -> dict[str, Any]:
    """Cadastra o produto com estoque, preco e a primeira versao do anuncio.

    No painel ele ja vai ao ar. Pelo WhatsApp nasce como rascunho e espera a aprovacao do gestor.
    """
    cleaned_sku = sku.strip().upper()
    cleaned_name = name.strip()
    if len(cleaned_name) < 2 or not cleaned_sku:
        raise DomainValidationError("Nome e SKU do produto são obrigatórios.")
    _check_price(Decimal(price))
    _check_stock(quantity_available)
    if db.get(Category, category_id) is None:
        raise ResourceNotFoundError(f"Categoria {category_id} não encontrada.")
    if db.scalar(select(Product.id).where(Product.sku == cleaned_sku)) is not None:
        raise DomainValidationError(f"Já existe um produto cadastrado com SKU '{cleaned_sku}'.")

    base_slug = _slugify(cleaned_name)
    slug = base_slug
    if db.scalar(select(Product.id).where(Product.slug == slug)) is not None:
        slug = f"{base_slug}-{cleaned_sku.lower()}"

    direct_publish = (source_channel == "web_admin") if publish_immediately is None else bool(publish_immediately)
    initial_state = "PUBLISHED" if direct_publish else "DRAFT"

    product = Product(
        sku=cleaned_sku[:64],
        name=cleaned_name[:200],
        slug=slug[:220],
        description=description.strip(),
        specifications_json=dict(specifications or {}),
        price=Decimal(price),
        category_id=category_id,
        is_active=True,
        is_featured=False,
        workflow_status=initial_state,
        has_variants=bool(variants),
    )
    _set_on_request(product, bool(on_request), on_request_days)
    db.add(product)
    try:
        db.flush()
    except IntegrityError as exc:
        # Dois cliques em salvar: o outro cadastrou entre a conferencia e a gravacao
        db.rollback()
        raise DomainValidationError(
            f"Já existe um produto cadastrado com SKU '{cleaned_sku}'."
        ) from exc

    db.add(
        Inventory(
            product_id=product.id,
            quantity_available=int(quantity_available),
            quantity_reserved=0,
        )
    )
    db.add(
        ProductPrice(
            product_id=product.id,
            regular_price=Decimal(price),
            is_current=True,
            created_by_user_id=actor_user.id if actor_user else None,
        )
    )
    if attributes:
        _sync_attributes(db, product, attributes_data=attributes)
    if variants:
        _sync_variants_and_inventory(db, product, variants_data=variants)

    db.flush()
    full_prod = _load_product_full(db, product.id)
    version = _create_product_version(
        db, full_prod, state=initial_state, source_channel=source_channel, actor_user=actor_user
    )
    if direct_publish:
        full_prod.active_version_id = version.id
    record_audit_log(
        db,
        action="product.created",
        entity_type="product",
        entity_id=full_prod.id,
        actor_user=actor_user,
        actor_channel=source_channel,
        after_data={
            "sku": full_prod.sku,
            "price": str(full_prod.price),
            "version_id": version.id,
            "workflow_status": initial_state,
        },
    )
    db.commit()
    return serialize_product(_load_product_full(db, full_prod.id)).model_dump(mode="json")


def update_product(
    db: Session,
    product_id: int,
    *,
    name: str | None = None,
    description: str | None = None,
    category_id: int | None = None,
    price: Decimal | None = None,
    quantity_available: int | None = None,
    stock_change: int | None = None,
    specifications: dict[str, Any] | None = None,
    attributes: list[dict[str, Any]] | None = None,
    variants: list[dict[str, Any]] | None = None,
    source_channel: str = "web_admin",
    actor_user: User | None = None,
    publish_immediately: bool | None = None,
    on_request: bool | None = None,
    on_request_days: str | None = None,
) -> dict[str, Any]:
    """Muda o que foi informado e guarda uma versao nova. O que vier None fica como esta.

    No painel a mudanca vai ao ar na hora; pelo WhatsApp ela pede nova aprovacao.
    As telas enviam `stock_change` (+5, -2). `quantity_available` define o estoque para venda e
    serve para ordens diretas, como "estoque do SKU 10" no WhatsApp.
    """
    if quantity_available is not None and stock_change is not None:
        raise DomainValidationError("Informe o estoque novo ou a diferença, não os dois.")
    product = _load_product_full(db, product_id)
    before = {"name": product.name, "price": str(product.price), "workflow_status": product.workflow_status}

    if name is not None:
        cleaned = name.strip()
        if len(cleaned) < 2:
            raise DomainValidationError("Nome do produto precisa ter ao menos 2 caracteres.")
        product.name = cleaned[:200]
    if description is not None:
        product.description = description.strip()
    if category_id is not None:
        if db.get(Category, category_id) is None:
            raise ResourceNotFoundError(f"Categoria {category_id} não encontrada.")
        product.category_id = category_id
    if specifications is not None:
        product.specifications_json = dict(specifications)
    _set_on_request(product, on_request, on_request_days)

    if price is not None:
        new_price = Decimal(price)
        _check_price(new_price)
        if new_price != Decimal(product.price):
            for old_price in db.scalars(
                select(ProductPrice).where(
                    ProductPrice.product_id == product.id,
                    ProductPrice.variant_id.is_(None),
                    ProductPrice.is_current.is_(True),
                )
            ).all():
                old_price.is_current = False
            db.flush()
            db.add(
                ProductPrice(
                    product_id=product.id,
                    regular_price=new_price,
                    is_current=True,
                    created_by_user_id=actor_user.id if actor_user else None,
                )
            )
            product.price = new_price

    stock_log: dict[str, int] = {}
    if product.inventory is not None and (quantity_available is not None or stock_change):
        _write_stock(db, product, sellable=quantity_available, change=stock_change or None)
        stock_log["stock"] = product.inventory.sellable_quantity
        if stock_change:
            stock_log["stock_change"] = stock_change

    if attributes is not None:
        _sync_attributes(db, product, attributes_data=attributes)
    if variants is not None:
        _sync_variants_and_inventory(db, product, variants_data=variants)

    superseded = _supersede_pending_approvals(db, product)
    direct_publish = (source_channel == "web_admin") if publish_immediately is None else bool(publish_immediately)
    target_state = "PUBLISHED" if direct_publish else "DRAFT"
    product.workflow_status = target_state
    db.flush()
    reloaded = _load_product_full(db, product.id)
    version = _create_product_version(
        db, reloaded, state=target_state, source_channel=source_channel, actor_user=actor_user
    )
    if direct_publish:
        reloaded.active_version_id = version.id
    record_audit_log(
        db,
        action="product.updated",
        entity_type="product",
        entity_id=product.id,
        actor_user=actor_user,
        actor_channel=source_channel,
        before_data=before,
        after_data={
            "name": reloaded.name,
            "price": str(reloaded.price),
            "version_id": version.id,
            "superseded_approvals": superseded,
            **({} if on_request is None else {"on_request": on_request}),
            **stock_log,
        },
    )
    db.commit()
    return serialize_product(_load_product_full(db, product.id)).model_dump(mode="json")


def delete_product(
    db: Session,
    product_id: int,
    *,
    actor_user: User | None = None,
    source_channel: str = "web_admin",
) -> dict[str, Any]:
    """Desativa logicamente produto, remove da vitrine e cancela aprovacoes pendentes."""
    product = _load_product_full(db, product_id)
    product.is_active = False
    product.is_featured = False
    product.showcase_position = None
    product.workflow_status = "CANCELLED"
    for ap in db.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.product_id == product.id,
            ApprovalRequest.state == "PENDING_APPROVAL",
        )
    ).all():
        ap.state = "CANCELLED"
    record_audit_log(
        db,
        action="product.deleted",
        entity_type="product",
        entity_id=product.id,
        actor_user=actor_user,
        actor_channel=source_channel,
        after_data={"sku": product.sku, "is_active": False},
    )
    db.commit()
    return {"deleted": True, "product_id": product.id, "sku": product.sku}


def attach_product_image(
    db: Session,
    *,
    product_id: int,
    filename: str,
    content: bytes,
    storage: ObjectStorage,
    role: str = "original",
    is_primary: bool = True,
    version_id: int | None = None,
    actor_user: User | None = None,
    source_channel: str = "web_admin",
) -> dict[str, Any]:
    """Guarda a foto e liga ao produto. Se o banco recusar, o arquivo e apagado para nao sobrar solto."""
    if role not in {"original", "ai_generated", "preview", "gallery", "banner"}:
        raise DomainValidationError("Papel de imagem inválido.")
    mime_type, ext = _validate_image_bytes(filename, content)
    product = _load_product_full(db, product_id)
    safe_name = sanitize_media_filename(filename, ext)
    storage_key = f"products/{product.id}/{role}/{secrets.token_hex(6)}_{safe_name}"
    stored = storage.put_bytes(storage_key, content, content_type=mime_type)

    if is_primary:
        for existing in product.images or []:
            existing.is_primary = False
        product.image_url = stored.url

    img = ProductImage(
        product_id=product.id,
        version_id=version_id or product.draft_version_id,
        role=role,
        storage_key=stored.key,
        public_url=stored.url,
        mime_type=mime_type,
        sha256=stored.sha256,
        is_primary=is_primary,
        display_order=len(product.images or []),
    )
    try:
        db.add(img)
        db.flush()
        record_audit_log(
            db,
            action="product.image_attached",
            entity_type="product_image",
            entity_id=img.id,
            actor_user=actor_user,
            actor_channel=source_channel,
            after_data={"product_id": product.id, "role": role, "storage_key": stored.key},
        )
        db.commit()
        db.refresh(img)
    except Exception:
        db.rollback()
        try:
            storage.delete(stored.key)
        except Exception:
            pass
        raise
    return {
        "id": img.id,
        "product_id": img.product_id,
        "role": img.role,
        "storage_key": img.storage_key,
        "public_url": img.public_url,
        "sha256": img.sha256,
        "is_primary": img.is_primary,
    }


def set_showcase_slot(
    db: Session,
    *,
    product_id: int,
    is_featured: bool,
    position: int | None = None,
    actor_user: User | None = None,
) -> dict[str, Any]:
    """Destaca produto PUBLICADO na vitrine respeitando o limite configuravel em StoreSettings."""
    with _SHOWCASE_LOCK:
        # Trava StoreSettings no banco para evitar ultrapassar showcase_limit sob concorrencia
        _ = db.scalar(select(StoreSettings).with_for_update().limit(1))
        product = _load_product_full(db, product_id)
        store_cfg = get_store_settings_snapshot(db)
        showcase_limit = int(store_cfg["showcase_limit"])

        if is_featured:
            if not product.is_active or product.workflow_status != "PUBLISHED":
                raise DomainValidationError(
                    "Apenas produtos ativos e publicados (aprovados via WhatsApp) podem entrar na vitrine."
                )
            current_featured = int(
                db.scalar(
                    select(func.count(Product.id)).where(
                        Product.is_active.is_(True),
                        Product.workflow_status == "PUBLISHED",
                        Product.is_featured.is_(True),
                        Product.id != product.id,
                    )
                )
                or 0
            )
            if current_featured >= showcase_limit:
                raise DomainValidationError(
                    f"Limite da vitrine atingido ({showcase_limit} produtos). Remova um destaque ou ajuste o limite da loja.",
                    details={"showcase_limit": showcase_limit, "current_featured": current_featured},
                )
            product.is_featured = True
            product.showcase_position = position if position is not None else current_featured + 1
        else:
            product.is_featured = False
            product.showcase_position = None

        record_audit_log(
            db,
            action="product.showcase_updated",
            entity_type="product",
            entity_id=product.id,
            actor_user=actor_user,
            after_data={"is_featured": product.is_featured, "showcase_position": product.showcase_position},
        )
        db.commit()
        return serialize_product(_load_product_full(db, product.id)).model_dump(mode="json")


def submit_for_approval(
    db: Session,
    *,
    product_id: int,
    actor_user: User | None = None,
    approver_user_id: int | None = None,
    approver_phone_e164: str | None = None,
    ttl_hours: int = 24,
    source_channel: str = "web_admin",
) -> dict[str, Any]:
    """Manda o anuncio para aprovacao e gera o codigo que o gestor responde no WhatsApp."""
    product = _load_product_full(db, product_id)
    if not product.is_active:
        raise DomainValidationError("Produto inativo não pode ser enviado para aprovação.")

    version = db.get(ProductVersion, product.draft_version_id) if product.draft_version_id else None
    if version is None:
        version = _create_product_version(
            db, product, state="PENDING_APPROVAL", source_channel=source_channel, actor_user=actor_user
        )
    else:
        version.state = "PENDING_APPROVAL"

    _supersede_pending_approvals(db, product)
    product.workflow_status = "PENDING_APPROVAL"

    plain_code = f"APR-{secrets.token_hex(3).upper()}"
    expires_at = utc_now() + timedelta(hours=max(1, int(ttl_hours)))
    approval = ApprovalRequest(
        product_id=product.id,
        version_id=version.id,
        requested_by_user_id=actor_user.id if actor_user else None,
        approver_user_id=approver_user_id or (actor_user.id if actor_user else None),
        approver_phone_e164=approver_phone_e164,
        action_type="publish",
        approval_code_hash=hash_password(plain_code),
        code_hint=plain_code[:6] + "***",
        state="PENDING_APPROVAL",
        expires_at=expires_at,
    )
    db.add(approval)
    db.flush()
    record_audit_log(
        db,
        action="product.submitted_for_approval",
        entity_type="approval_request",
        entity_id=approval.id,
        actor_user=actor_user,
        actor_channel=source_channel,
        after_data={"product_id": product.id, "version_id": version.id, "code_hint": approval.code_hint},
    )
    db.commit()
    return {
        "approval_id": approval.id,
        "product_id": product.id,
        "version_id": version.id,
        "version_number": version.version_number,
        "state": approval.state,
        "approval_code": plain_code,
        "code_hint": approval.code_hint,
        "expires_at": approval.expires_at.isoformat(),
    }


def process_approval_decision(
    db: Session,
    *,
    approval_id: int,
    approval_code: str,
    decision: Literal["approve", "reject"],
    decision_channel: str,
    approver_user: User,
    rejection_reason: str | None = None,
) -> dict[str, Any]:
    """Aprova ou recusa uma versao do produto. Publicar por aqui so vale pelo WhatsApp do gestor."""
    if decision == "approve" and decision_channel != "whatsapp":
        raise AuthorizationError(
            "A aprovação final para publicação ocorre exclusivamente pelo WhatsApp do gestor autorizado."
        )

    approval = db.get(ApprovalRequest, approval_id)
    if approval is None:
        raise ResourceNotFoundError(f"Solicitação de aprovação {approval_id} não encontrada.")

    product = _load_product_full(db, approval.product_id)
    now = utc_now()
    if approval.state != "PENDING_APPROVAL":
        raise DomainValidationError(f"Solicitação não está mais pendente (estado atual: {approval.state}).")
    if approval.expires_at.replace(tzinfo=now.tzinfo) <= now if approval.expires_at.tzinfo is None else approval.expires_at <= now:
        approval.state = "EXPIRED"
        db.commit()
        raise DomainValidationError("Solicitação de aprovação expirada. Envie uma nova prévia.")
    if approval.version_id != product.draft_version_id:
        approval.state = "SUPERSEDED"
        db.commit()
        raise DomainValidationError("O produto foi alterado após esta solicitação. Gere nova aprovação.")
    if not verify_password(approval_code.strip().upper(), approval.approval_code_hash):
        raise AuthorizationError("Código de aprovação inválido.")

    version = db.get(ProductVersion, approval.version_id)
    approval.decided_at = now
    approval.decision_channel = decision_channel
    approval.approver_user_id = approver_user.id

    if decision == "approve":
        approval.state = "APPROVED"
        if version is not None:
            version.state = "PUBLISHED"
        product.workflow_status = "PUBLISHED"
        product.active_version_id = approval.version_id
        action_name = "approval.approved_and_published"
    else:
        approval.state = "REJECTED"
        approval.decision_notes = rejection_reason
        if version is not None:
            version.state = "REJECTED"
        product.workflow_status = "REJECTED"
        action_name = "approval.rejected"

    record_audit_log(
        db,
        action=action_name,
        entity_type="approval_request",
        entity_id=approval.id,
        actor_user=approver_user,
        actor_channel=decision_channel,
        after_data={
            "product_id": product.id,
            "version_id": approval.version_id,
            "workflow_status": product.workflow_status,
        },
    )
    db.commit()
    return {
        "approval_id": approval.id,
        "product_id": product.id,
        "version_id": approval.version_id,
        "state": approval.state,
        "workflow_status": product.workflow_status,
    }


def get_product_history(db: Session, product_id: int) -> dict[str, Any]:
    """Retorna historico de versoes, precos, imagens e aprovacoes do produto."""
    product = _load_product_full(db, product_id)
    approvals = db.scalars(
        select(ApprovalRequest)
        .where(ApprovalRequest.product_id == product.id)
        .order_by(ApprovalRequest.id.desc())
    ).all()
    audits = db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "product", AuditLog.entity_id == str(product.id))
        .order_by(AuditLog.id.desc())
        .limit(30)
    ).all()
    return {
        "product": serialize_product(product).model_dump(mode="json"),
        "versions": [
            {
                "id": v.id,
                "version_number": v.version_number,
                "state": v.state,
                "source_channel": v.source_channel,
                "snapshot": v.snapshot_json,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in sorted(product.versions or [], key=lambda x: x.version_number, reverse=True)
        ],
        "price_history": [
            {
                "id": p.id,
                "regular_price": str(p.regular_price),
                "promotional_price": str(p.promotional_price) if p.promotional_price is not None else None,
                "is_current": bool(p.is_current),
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in sorted(product.prices or [], key=lambda x: x.id, reverse=True)
        ],
        "approvals": [
            {
                "id": a.id,
                "version_id": a.version_id,
                "code_hint": a.code_hint,
                "state": a.state,
                "decision_channel": a.decision_channel,
                "expires_at": a.expires_at.isoformat() if a.expires_at else None,
                "decided_at": a.decided_at.isoformat() if a.decided_at else None,
            }
            for a in approvals
        ],
        "audit_logs": [
            {
                "id": log.id,
                "action": log.action,
                "actor_channel": log.actor_channel,
                "after_json": log.after_json,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in audits
        ],
    }


def suggest_next_sku(db: Session, *, prefix: str | None = None) -> dict[str, Any]:
    """Sugere o proximo SKU sequencial com base nos produtos ja cadastrados."""
    rows = db.scalars(select(Product.sku)).all()
    existing_raw = [str(s).strip() for s in rows if s and str(s).strip()]
    existing_upper = {s.upper() for s in existing_raw}

    requested_prefix = (prefix or "").strip().upper() or None
    parsed: list[tuple[str, int, int, str]] = []  # (prefix, number, width, original)
    for sku in existing_raw:
        match = re.match(r"^(.*?)(\d+)$", sku.upper())
        if not match:
            continue
        pref, digits = match.group(1), match.group(2)
        parsed.append((pref, int(digits), len(digits), sku))

    if not parsed:
        chosen_prefix = requested_prefix or "AX-"
        width = 3
        next_num = 1
        based_on: str | None = None
    else:
        if requested_prefix:
            matching = [item for item in parsed if item[0] == requested_prefix]
            chosen_prefix = requested_prefix
        else:
            counts: dict[str, int] = {}
            for pref, _num, _w, _orig in parsed:
                counts[pref] = counts.get(pref, 0) + 1
            chosen_prefix = max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
            matching = [item for item in parsed if item[0] == chosen_prefix]

        if matching:
            highest = max(matching, key=lambda item: item[1])
            width = max(3, max(item[2] for item in matching))
            next_num = highest[1] + 1
            based_on = highest[3]
        else:
            width = 3
            next_num = 1
            based_on = None

    candidate = f"{chosen_prefix}{next_num:0{width}d}"
    while candidate.upper() in existing_upper:
        next_num += 1
        candidate = f"{chosen_prefix}{next_num:0{width}d}"

    return {
        "sku": candidate,
        "prefix": chosen_prefix,
        "sequence": next_num,
        "based_on": based_on,
    }
