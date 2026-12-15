"""Rotas web (Jinja2) da loja publica e do painel administrativo privado."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import Customer, HumanHandoff, User
from app.database.session import get_db
from app.exceptions import AuthorizationError
from app.routes.deps import get_current_user_optional, get_optional_cart_token
from app.services import auth_service, cart_service, catalog_service, order_service

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "frontend" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(include_in_schema=False)


def _get_cart_item_count(db: Session, cart_token: str | None, user: User | None) -> int:
    return cart_service.get_cart_item_count_readonly(db, cart_token=cart_token, user=user)


def _render_no_cache(
    request: Request, name: str, context: dict
) -> HTMLResponse:
    response = templates.TemplateResponse(request=request, name=name, context=context)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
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
    categories = catalog_service.list_categories(db)
    total_all = sum(c.product_count for c in categories)
    catalog_res = catalog_service.search_products(
        db,
        query=q,
        category_slug=category,
        in_stock_only=in_stock_only,
        limit=60,
    )
    showcase_pool = (
        catalog_res.items
        if (not q and not category and not in_stock_only)
        else catalog_service.search_products(db, limit=30).items
    )
    hero_slides, initial_slide_idx = _build_hero_slides(showcase_pool, category)
    department_cards = _build_department_cards(categories, showcase_pool, hero_slides)
    return _render_no_cache(
        request=request,
        name="store/home.html",
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "categories": categories,
            "total_all": total_all,
            "products": catalog_res.items,
            "hero_slides": hero_slides,
            "initial_slide_idx": initial_slide_idx,
            "department_cards": department_cards,
            "search_query": q or "",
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

    return _render_no_cache(
        request=request,
        name="store/product_detail.html",
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "product": product,
            "all_products": all_products,
            "current_product_idx": current_idx,
            "prev_product": prev_product,
            "next_product": next_product,
            "search_query": "",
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
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "search_query": "",
        },
    )


@router.get("/checkout", response_class=HTMLResponse)
def storefront_checkout(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    default_address = ""
    if current_user is not None:
        customer = db.scalar(select(Customer).where(Customer.user_id == current_user.id))
        if customer and customer.address:
            parts = [customer.address, customer.city, customer.state]
            default_address = ", ".join(p for p in parts if p)
    return templates.TemplateResponse(
        request=request,
        name="store/checkout.html",
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "default_address": default_address,
            "search_query": "",
        },
    )


@router.get("/pedidos", response_class=HTMLResponse)
def storefront_orders(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    if current_user is None:
        return RedirectResponse(url="/login?next=/pedidos", status_code=status.HTTP_303_SEE_OTHER)

    orders_list = order_service.list_user_orders(db, user=current_user)
    return templates.TemplateResponse(
        request=request,
        name="store/orders.html",
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "orders": orders_list.items,
            "search_query": "",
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
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    return templates.TemplateResponse(
        request=request,
        name="store/login.html",
        context={
            "current_user": current_user,
            "cart_count": _get_cart_item_count(db, cart_token, current_user),
            "next_url": safe_next,
            "search_query": "",
        },
    )


@router.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    if current_user is not None and current_user.role == "admin":
        return RedirectResponse(url="/admin", status_code=status.HTTP_303_SEE_OTHER)
    return _render_no_cache(
        request=request,
        name="admin/login.html",
        context={"needs_admin_setup": not auth_service.has_admin_user(db)},
    )


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard_page(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    """Private Admin Dashboard enforcing backend authentication and role authorization."""
    if current_user is None:
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_303_SEE_OTHER)
    if current_user.role != "admin":
        raise AuthorizationError("Administrator privileges required to access /admin")

    rag_status = request.app.state.rag_service.get_status(db)
    pending_handoffs = int(
        db.scalar(select(func.count(HumanHandoff.id)).where(HumanHandoff.status != "resolved")) or 0
    )
    return _render_no_cache(
        request=request,
        name="admin/dashboard.html",
        context={
            "admin_user": current_user,
            "rag_status": rag_status,
            "pending_handoffs": pending_handoffs,
        },
    )
