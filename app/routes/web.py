"""Rotas web (Jinja2) da loja publica e do painel administrativo privado."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.models import Customer, HumanHandoff, Order, PaymentTransaction, User
from app.database.session import get_db
from app.exceptions import AuthorizationError, ResourceNotFoundError
from app.routes.deps import (
    WEBSITE_2FA_COOKIE_NAME,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.services import (
    auth_service,
    cart_service,
    catalog_service,
    mercadopago_service,
    operations_service,
    order_service,
    rbac_service,
    store_config_service,
)
from app.services.totp_service import generate_qr_svg_data_uri

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "frontend" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


def _get_cart_item_count(db: Session, cart_token: str | None, user: User | None) -> int:
    return cart_service.get_cart_item_count_readonly(db, cart_token=cart_token, user=user)


def _render_no_cache(
    request: Request, name: str, context: dict
) -> HTMLResponse:
    response = templates.TemplateResponse(request=request, name=name, context=context)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def _build_hero_slides(all_products: list, active_category: str | None) -> tuple[list, int]:
    """Seleciona ate 4 destaques com variedade de categorias para o Hero."""
    if not all_products:
        return [], 0

    chosen: list = []
    seen_cats: set[str] = set()
    for prod in all_products:
        if prod.is_featured and prod.category_slug not in seen_cats:
            chosen.append(prod)
            seen_cats.add(prod.category_slug)
        if len(chosen) >= 4:
            break
    for prod in all_products:
        if len(chosen) >= 4:
            break
        if prod.category_slug not in seen_cats and prod.inventory.is_in_stock:
            chosen.append(prod)
            seen_cats.add(prod.category_slug)
    for prod in all_products:
        if len(chosen) >= 4:
            break
        if prod.id not in {c.id for c in chosen} and prod.inventory.is_in_stock:
            chosen.append(prod)

    initial_idx = 0
    if active_category:
        for idx, prod in enumerate(chosen):
            if prod.category_slug == active_category:
                initial_idx = idx
                break
    return chosen, initial_idx


def _build_department_cards(categories: list, showcase_pool: list, hero_slides: list) -> list[dict]:
    """Monta 1 card por categoria real usando sempre um produto distinto dos destaques do Hero."""
    fallback_img = "/static/images/favicon.svg"
    hero_ids = {p.id for p in hero_slides}
    used_product_ids: set[int] = set()
    by_category: dict[str, str] = {}

    # Primeira passada: prioriza produtos que NAO aparecem no Hero
    for prod in showcase_pool:
        if (
            prod.category_slug not in by_category
            and prod.id not in hero_ids
            and prod.id not in used_product_ids
            and prod.image_url
        ):
            by_category[prod.category_slug] = prod.image_url
            used_product_ids.add(prod.id)

    # Segunda passada de seguranca caso alguma categoria so possua itens no Hero
    for prod in showcase_pool:
        if prod.category_slug not in by_category and prod.image_url:
            by_category[prod.category_slug] = prod.image_url

    cards: list[dict] = []
    for cat in categories:
        cards.append(
            {
                "title": cat.name,
                "subtitle": f"{cat.product_count} ofertas",
                "href": f"/?category={cat.slug}#vitrine-ofertas",
                "image_url": by_category.get(cat.slug) or fallback_img,
                "slug": cat.slug,
            }
        )
    return cards


def _common_store_context(
    request: Request,
    db: Session,
    *,
    current_user: User | None,
    cart_token: str | None,
    search_query: str = "",
) -> dict:
    store_cfg = store_config_service.get_store_settings_snapshot(
        db, settings=getattr(request.app.state, "settings", None)
    )
    return {
        "current_user": current_user,
        "cart_count": _get_cart_item_count(db, cart_token, current_user),
        "search_query": search_query,
        "store_cfg": store_cfg,
    }


@router.get("/", response_class=HTMLResponse)
def storefront_home(
    request: Request,
    q: str | None = Query(default=None, max_length=120),
    category: str | None = Query(default=None, max_length=140),
    in_stock_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    base_ctx = _common_store_context(
        request, db, current_user=current_user, cart_token=cart_token, search_query=q or ""
    )
    store_cfg = base_ctx["store_cfg"]
    showcase_limit = int(store_cfg.get("showcase_limit") or 10)
    has_filters = bool(q or category or in_stock_only)

    categories = catalog_service.list_categories(db)
    total_all = sum(c.product_count for c in categories)
    catalog_res = catalog_service.search_products(
        db,
        query=q,
        category_slug=category,
        in_stock_only=in_stock_only,
        featured_only=False,
        limit=60 if has_filters else showcase_limit,
    )
    showcase_pool = (
        catalog_res.items
        if not has_filters
        else catalog_service.search_products(db, limit=30).items
    )
    hero_slides, initial_slide_idx = _build_hero_slides(showcase_pool, category)
    department_cards = _build_department_cards(categories, showcase_pool, hero_slides)
    return _render_no_cache(
        request=request,
        name="store/home.html",
        context={
            **base_ctx,
            "categories": categories,
            "total_all": total_all,
            "showcase_limit": showcase_limit,
            "products": catalog_res.items,
            "hero_slides": hero_slides,
            "initial_slide_idx": initial_slide_idx,
            "department_cards": department_cards,
            "active_category": category or "",
            "in_stock_only": in_stock_only,
        },
    )


@router.get("/produto/{identifier}", response_class=HTMLResponse)
def storefront_product_detail(
    identifier: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    product = catalog_service.get_product_by_identifier(db, identifier)
    all_products = catalog_service.search_products(db, limit=20).items
    idx_list = [i for i, p in enumerate(all_products) if p.id == product.id]
    current_idx = idx_list[0] if idx_list else 0
    prev_product = all_products[(current_idx - 1) % len(all_products)] if len(all_products) > 1 else None
    next_product = all_products[(current_idx + 1) % len(all_products)] if len(all_products) > 1 else None
    base_ctx = _common_store_context(
        request, db, current_user=current_user, cart_token=cart_token
    )

    return _render_no_cache(
        request=request,
        name="store/product_detail.html",
        context={
            **base_ctx,
            "product": product,
            "all_products": all_products,
            "current_product_idx": current_idx,
            "prev_product": prev_product,
            "next_product": next_product,
        },
    )


@router.get("/carrinho", response_class=HTMLResponse)
def storefront_cart(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="store/cart.html",
        context=_common_store_context(
            request, db, current_user=current_user, cart_token=cart_token
        ),
    )


@router.get("/checkout", response_class=HTMLResponse)
def storefront_checkout(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    default_address = ""
    default_name = current_user.full_name if current_user is not None else ""
    default_phone = ""
    if current_user is not None:
        customer = db.scalar(select(Customer).where(Customer.user_id == current_user.id))
        if customer is not None:
            if customer.name:
                default_name = customer.name
            if customer.phone:
                default_phone = customer.phone
            if customer.address:
                parts = [customer.address, customer.city, customer.state]
                default_address = ", ".join(p for p in parts if p)
    mp_checkout = mercadopago_service.is_mercadopago_checkout_ready(db)
    return _render_no_cache(
        request=request,
        name="store/checkout.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "default_address": default_address,
            "default_name": default_name,
            "default_phone": default_phone,
            "mp_checkout": mp_checkout,
        },
    )


@router.get("/checkout/mercadopago/sandbox/{order_number}", response_class=HTMLResponse)
def mercadopago_sandbox_checkout_page(
    order_number: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    clean_num = order_number.strip().upper()
    if current_user is None:
        safe_code = quote(clean_num[:64], safe="")
        return RedirectResponse(
            url=f"/login?next=/checkout/mercadopago/sandbox/{safe_code}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    order = db.scalar(select(Order).where(Order.order_number == clean_num))
    if order is None:
        raise ResourceNotFoundError(f"Pedido '{order_number}' não encontrado.")
    if order.user_id != current_user.id and not rbac_service.is_admin_role(current_user.role):
        raise AuthorizationError("Você não tem permissão para acessar este checkout.")

    tx = db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.order_id == order.id)
    )
    pix_code = (
        f"00020101021226370014BR.GOV.BCB.PIX0115SANDBOX{order.order_number}"
        f"5204000053039865802BR5910ALPHATRIX6009SAO_PAULO6304ABCD"
    )
    pix_qr_uri = generate_qr_svg_data_uri(pix_code, scale=5)
    mp_ready = mercadopago_service.is_mercadopago_checkout_ready(db)
    return _render_no_cache(
        request=request,
        name="store/mp_sandbox_checkout.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "order": order,
            "tx": tx,
            "pix_code": pix_code,
            "pix_qr_uri": pix_qr_uri,
            "mp_ready": mp_ready,
        },
    )


@router.get("/checkout/mercadopago/retorno", response_class=HTMLResponse)
def mercadopago_return_redirect(
    request: Request,
    order_number: str | None = Query(default=None),
    result: str | None = Query(default=None),
    payment_id: str | None = Query(default=None),
    collection_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    settings = getattr(request.app.state, "settings", None) or get_settings()
    resolved_payment_id = (payment_id or collection_id or "").strip() or None
    if resolved_payment_id:
        try:
            mercadopago_service.reconcile_mercadopago_payment(
                db,
                settings,
                data_id=resolved_payment_id,
                external_reference=order_number,
                event_id=f"return:{resolved_payment_id}",
                wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
                mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
            )
        except Exception:
            pass

    clean_num = quote((order_number or "").strip().upper()[:64], safe="")
    clean_res = (result or "pending").strip().lower()
    if clean_res not in {"success", "pending", "failure"}:
        clean_res = "pending"
    return RedirectResponse(
        url=f"/pedidos?mp_order={clean_num}&mp_result={clean_res}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/conectar-pagamentos", response_class=HTMLResponse)
def connect_payments_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    settings = getattr(request.app.state, "settings", None) or get_settings()
    store_cfg = store_config_service.get_store_settings_snapshot(db, settings=settings)
    is_admin_logged_in = (
        current_user is not None
        and bool(current_user.totp_verified)
        and rbac_service.is_admin_role(current_user.role)
    )
    mp_status = (
        mercadopago_service.get_mercadopago_status(db, settings)
        if is_admin_logged_in
        else None
    )
    mp_transactions = (
        mercadopago_service.list_payment_transactions(db, limit=10)
        if is_admin_logged_in
        else []
    )
    return _render_no_cache(
        request=request,
        name="admin/connect_payments.html",
        context={
            "store_cfg": store_cfg,
            "current_user": current_user,
            "is_admin_logged_in": is_admin_logged_in,
            "needs_admin_setup": not auth_service.has_admin_user(db),
            "mp_status": mp_status,
            "mp_transactions": mp_transactions,
        },
    )


@router.get("/pedidos", response_class=HTMLResponse)
def storefront_orders(
    request: Request,
    mp_order: str | None = Query(default=None),
    mp_result: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    if current_user is None:
        return RedirectResponse(url="/login?next=/pedidos", status_code=status.HTTP_303_SEE_OTHER)

    orders_list = order_service.list_user_orders(db, user=current_user)
    return _render_no_cache(
        request=request,
        name="store/orders.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "orders": orders_list.items,
            "mp_order": (mp_order or "").strip().upper(),
            "mp_result": (mp_result or "").strip().lower(),
        },
    )


@router.get("/reservas", response_class=HTMLResponse)
def storefront_reservation_search(
    request: Request,
    code: str | None = Query(default=None),
    phone: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    resv_data = None
    searched = bool((code or "").strip() or (phone or "").strip())
    if searched:
        resv_data = operations_service.lookup_reservation_logic(
            db,
            reservation_code=code,
            customer_phone=phone,
            raise_if_missing=False,
            mask_pii=True,
            requesting_user=current_user,
        )
        if not resv_data.get("found"):
            resv_data = None
    mp_checkout = mercadopago_service.is_mercadopago_checkout_ready(db)
    return _render_no_cache(
        request=request,
        name="store/reservation.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "reservation": resv_data,
            "searched": searched,
            "search_code": (code or "").strip().upper(),
            "mp_checkout": mp_checkout,
        },
    )


@router.get("/reservas/{reservation_code}", response_class=HTMLResponse)
def storefront_reservation_detail(
    reservation_code: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    clean_code = reservation_code.strip().upper()
    resv_data = operations_service.lookup_reservation_logic(
        db,
        reservation_code=clean_code,
        raise_if_missing=False,
        mask_pii=True,
        requesting_user=current_user,
    )
    mp_checkout = mercadopago_service.is_mercadopago_checkout_ready(db)
    return _render_no_cache(
        request=request,
        name="store/reservation.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "reservation": resv_data if resv_data.get("found") else None,
            "searched": True,
            "search_code": clean_code,
            "mp_checkout": mp_checkout,
        },
    )


@router.get("/login", response_class=HTMLResponse)
def storefront_login(
    request: Request,
    next: str = Query(default="/"),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    # Protecao contra Open Redirect (bloqueia //, /\, backslashes, caracteres de controle e netloc externo)
    parsed_next = urlparse(next)
    safe_next = (
        next
        if (
            next.startswith("/")
            and not next.startswith(("//", "/\\"))
            and "\\" not in next
            and not any(ord(ch) < 32 for ch in next)
            and not parsed_next.scheme
            and not parsed_next.netloc
        )
        else "/"
    )
    return templates.TemplateResponse(
        request=request,
        name="store/login.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "next_url": safe_next,
        },
    )


@router.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    if (
        current_user is not None
        and current_user.totp_verified
        and rbac_service.is_panel_role(current_user.role)
    ):
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    settings = getattr(request.app.state, "settings", None)
    store_cfg = store_config_service.get_store_settings_snapshot(db, settings=settings)
    resp = _render_no_cache(
        request=request,
        name="admin/login.html",
        context={
            "needs_admin_setup": not auth_service.has_admin_user(db),
            "store_cfg": store_cfg,
        },
    )
    if current_user is None and settings is not None:
        resp.delete_cookie(key=settings.session_cookie_name, path="/")
        resp.delete_cookie(key="akitem_session", path="/")
        resp.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")
    return resp


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    """Private Admin Dashboard enforcing backend authentication, MFA verification, and RBAC."""
    settings = getattr(request.app.state, "settings", None)
    if current_user is None or not current_user.totp_verified:
        redir = RedirectResponse(url="/admin/login", status_code=status.HTTP_303_SEE_OTHER)
        if settings is not None:
            redir.delete_cookie(key=settings.session_cookie_name, path="/")
        redir.delete_cookie(key="akitem_session", path="/")
        redir.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")
        return redir
    if not rbac_service.is_panel_role(current_user.role):
        raise AuthorizationError("Administrator privileges required to access /admin")

    rag_status = request.app.state.rag_service.get_status(db)
    pending_handoffs = int(
        db.scalar(select(func.count(HumanHandoff.id)).where(HumanHandoff.status != "resolved")) or 0
    )
    store_cfg = store_config_service.get_store_settings_snapshot(
        db, settings=getattr(request.app.state, "settings", None)
    )
    return _render_no_cache(
        request=request,
        name="admin/dashboard.html",
        context={
            "admin_user": current_user,
            "rag_status": rag_status,
            "pending_handoffs": pending_handoffs,
            "store_cfg": store_cfg,
        },
    )
