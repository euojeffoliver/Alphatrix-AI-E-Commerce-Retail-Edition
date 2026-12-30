"""Rotas web (Jinja2) da loja publica e do painel administrativo privado."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.models import Customer, HumanHandoff, Order, PaymentTransaction, User
from app.database.session import get_db
from app.exceptions import AlphatrixBaseError, AuthorizationError, ResourceNotFoundError
from app.logging_config import redact_sensitive_text
from app.routes.deps import (
    WEBSITE_2FA_COOKIE_NAME,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.schemas.order import DELIVERY_RECEIVERS, DELIVERY_TIPS, is_pickup_address
from app.services.account_access import mask_phone, uses_authenticator
from app.services import (
    auth_service,
    cart_service,
    catalog_service,
    mercadopago_account,
    mercadopago_connection,
    mercadopago_service,
    operations_service,
    order_service,
    rbac_service,
    review_service,
    store_config_service,
)
from app.services.marketing_consent import has_consent
from app.services.pickup_deadline_service import pickup_deadline_from_today
from app.services.totp_service import generate_qr_svg_data_uri
from app.themes.presets import get_theme_preset
from app.timezone_utils import describe_opening_week, to_brasilia

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "frontend" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["semana"] = describe_opening_week
templates.env.filters["brasilia"] = lambda value: to_brasilia(value).strftime("%d/%m/%Y %H:%M")

logger = logging.getLogger(__name__)

router = APIRouter(include_in_schema=False)


def _get_cart_item_count(db: Session, cart_token: str | None, user: User | None) -> int:
    return cart_service.get_cart_item_count_readonly(db, cart_token=cart_token, user=user)


def render_no_cache(
    request: Request, name: str, context: dict
) -> HTMLResponse:
    response = templates.TemplateResponse(request=request, name=name, context=context)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


def _build_hero_slides(all_products: list, active_category: str | None) -> tuple[list, int]:
    """Ate 4 produtos no topo: os marcados na Vitrine, depois os disponiveis e, se sobrar lugar, os esgotados."""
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
    left = [prod for prod in all_products if prod.id not in {c.id for c in chosen}]
    left.sort(key=lambda prod: (not prod.is_featured, not prod.inventory.is_in_stock))
    chosen += left[: 4 - len(chosen)]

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


def _preview_theme(request: Request, store_cfg: dict, slug: str, user: User | None) -> None:
    """Mostra a loja com outro tema so nesta resposta. Nada e gravado, e so a gestao ve."""
    preset = get_theme_preset(slug)
    if preset is None or user is None or not rbac_service.user_has_permission(user, "store.manage"):
        return
    store_cfg["theme_tokens"] = {**(store_cfg.get("theme_tokens") or {}), **preset["theme_tokens"]}
    # As cores de uma campanha no ar cobririam o tema que a pessoa quer ver
    if store_cfg.get("campaign"):
        store_cfg["campaign"] = {**store_cfg["campaign"], "tokens": {}}
    # O painel abre a previa dentro da propria pagina
    request.state.allow_own_frame = True


@router.get("/", response_class=HTMLResponse)
def storefront_home(
    request: Request,
    q: str | None = Query(default=None, max_length=120),
    category: str | None = Query(default=None, max_length=140),
    in_stock_only: bool = Query(default=False),
    previa_tema: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    base_ctx = _common_store_context(
        request, db, current_user=current_user, cart_token=cart_token, search_query=q or ""
    )
    store_cfg = base_ctx["store_cfg"]
    if previa_tema:
        _preview_theme(request, store_cfg, previa_tema, current_user)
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
    return render_no_cache(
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

    return render_no_cache(
        request=request,
        name="store/product_detail.html",
        context={
            **base_ctx,
            "product": product,
            "all_products": all_products,
            "current_product_idx": current_idx,
            "prev_product": prev_product,
            "next_product": next_product,
            "reviews": review_service.product_reviews(db, product_id=product.id),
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


def _customer_of(db: Session, user: User | None) -> Customer | None:
    return db.scalar(select(Customer).where(Customer.user_id == user.id)) if user is not None else None


def _delivery_address_of(customer: Customer | None) -> str:
    """O endereco ja cadastrado, para o cliente nao digitar de novo."""
    if customer is None or not customer.address or is_pickup_address(customer.address):
        return ""
    return ", ".join(part for part in (customer.address, customer.city, customer.state) if part)


@router.get("/checkout", response_class=HTMLResponse)
def storefront_checkout(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    default_name = current_user.full_name if current_user is not None else ""
    default_phone = ""
    customer = _customer_of(db, current_user)
    if customer is not None:
        default_name = customer.name or default_name
        default_phone = customer.phone or ""
    mp_checkout = mercadopago_connection.is_mercadopago_checkout_ready(db)
    return render_no_cache(
        request=request,
        name="store/checkout.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "default_address": _delivery_address_of(customer),
            "default_name": default_name,
            "default_phone": default_phone,
            "mp_checkout": mp_checkout,
            "shipping_by_cep": cart_service.db_has_zones(db),
            "pickup_deadline": pickup_deadline_from_today(db),
            "delivery_receivers": DELIVERY_RECEIVERS,
            "delivery_tips": DELIVERY_TIPS,
        },
    )


@router.get("/pagamento-simulado/{order_number}", response_class=HTMLResponse)
@router.get(
    "/checkout/mercadopago/sandbox/{order_number}",
    response_class=HTMLResponse,
    include_in_schema=False,  # links de pedidos criados antes da mudanca de endereco
)
def simulated_checkout_page(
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
            url=f"/login?next=/pagamento-simulado/{safe_code}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    order = db.scalar(select(Order).where(Order.order_number == clean_num))
    if order is None:
        raise ResourceNotFoundError(f"Pedido '{order_number}' não encontrado.")
    if order.user_id != current_user.id and not rbac_service.is_admin_role(current_user.role):
        raise AuthorizationError("Você não tem permissão para acessar este checkout.")

    # Texto simples de proposito: nenhum aplicativo de banco reconhece como cobranca
    qr_uri = generate_qr_svg_data_uri(f"PAGAMENTO SIMULADO {order.order_number}", scale=5)
    return render_no_cache(
        request=request,
        name="store/simulated_checkout.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "order": order,
            "qr_uri": qr_uri,
        },
    )


_PAYMENT_RESULT_MAX_REFRESHES = 24
_PAYMENT_RESULT_REFRESH_SECONDS = 5


def _payment_result_state(order: Order, tx: PaymentTransaction | None, hint: str) -> str:
    """Define o aviso pelo estado gravado; o `hint` da URL nunca vale como prova de pagamento."""
    if order.payment_status == "refunded":
        return "refunded"
    if order.payment_status == "paid":
        return "review" if order.status == "cancelled" else "approved"
    if order.status == "cancelled":
        return "expired"
    if order.status != "pending":
        return "approved"
    if tx is not None and tx.status in {"rejected", "cancelled"}:
        return "rejected"
    if hint == "failure" and (tx is None or not tx.provider_payment_id):
        return "not_completed"
    return "pending"


def _payment_sync_allowed(request: Request) -> bool:
    """Pagina aberta sem login tambem consulta o Mercado Pago, entao cada IP tem um limite."""
    state = request.app.state
    allowed, _retry = state.rate_limiter.check(f"mp-sync:{state.resolve_client_ip(request)}")
    return allowed


def _run_payment_sync(db: Session, action) -> None:  # type: ignore[no-untyped-def]
    """Falha ao falar com o Mercado Pago nunca impede o cliente de ver a pagina de aviso."""
    try:
        action()
    except (AlphatrixBaseError, SQLAlchemyError, httpx.HTTPError, ValueError) as exc:
        db.rollback()
        logger.warning(
            "Falha ao conciliar retorno do Mercado Pago (%s): %s",
            type(exc).__name__,
            redact_sensitive_text(str(exc))[:180],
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
    # Sem pagamento, o Mercado Pago devolve o texto "null"
    resolved_payment_id = next(
        (v.strip() for v in (payment_id, collection_id) if v and v.strip().isdigit()), None
    )
    known_order = bool(order_number) and db.scalar(
        select(Order.id).where(Order.order_number == order_number.strip().upper()[:64])
    )
    if resolved_payment_id and known_order and _payment_sync_allowed(request):
        _run_payment_sync(
            db,
            lambda: mercadopago_service.reconcile_mercadopago_payment(
                db,
                settings,
                data_id=resolved_payment_id,
                wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
                mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
            ),
        )

    clean_num = quote((order_number or "").strip().upper()[:64], safe="")
    if not clean_num:
        return RedirectResponse(url="/pedidos", status_code=status.HTTP_303_SEE_OTHER)
    clean_res = (result or "pending").strip().lower()
    if clean_res not in {"success", "pending", "failure"}:
        clean_res = "pending"
    return RedirectResponse(
        url=f"/checkout/mercadopago/resultado/{clean_num}?result={clean_res}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.get("/pagamento/resultado/{order_number}", response_class=HTMLResponse)
@router.get("/checkout/mercadopago/resultado/{order_number}", response_class=HTMLResponse)
def mercadopago_payment_result(
    request: Request,
    order_number: str,
    result: str = Query(default="pending", max_length=16),
    attempt: int = Query(default=0, ge=0, le=_PAYMENT_RESULT_MAX_REFRESHES),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    """Aviso final do pagamento; abre sem login porque o retorno pode vir de outro dominio."""
    settings = getattr(request.app.state, "settings", None) or get_settings()
    clean_num = order_number.strip().upper()[:64]
    order = db.scalar(select(Order).where(Order.order_number == clean_num))
    if order is None:
        raise ResourceNotFoundError(f"Pedido '{clean_num}' não encontrado.")

    allowed, _retry = request.app.state.rate_limiter.check(f"mp-result:{clean_num}")
    if allowed and _payment_sync_allowed(request):
        _run_payment_sync(
            db,
            lambda: mercadopago_service.sync_order_payment(
                db,
                settings,
                order=order,
                wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
                mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
            ),
        )
        db.refresh(order)

    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    state = _payment_result_state(order, tx, result.strip().lower())
    simulated = bool(mercadopago_service.simulated_order_ids(db, [order.id]))
    result_path = "/pagamento/resultado" if simulated else "/checkout/mercadopago/resultado"
    auto_refresh = state == "pending" and attempt < _PAYMENT_RESULT_MAX_REFRESHES
    # Quem abre sem ser o dono ve apenas o aviso, sem valor nem link de pagamento
    is_owner = current_user is not None and current_user.id == order.user_id
    response = render_no_cache(
        request=request,
        name="store/payment_result.html",
        context={
            **_common_store_context(request, db, current_user=current_user, cart_token=cart_token),
            "state": state,
            "simulated": simulated,
            "result_path": result_path,
            "order_number": order.order_number,
            "order_total": order.total_amount if is_owner else None,
            "retry_url": tx.checkout_url if is_owner and tx is not None else None,
            "auto_refresh": auto_refresh,
        },
    )
    if auto_refresh:
        next_url = (
            f"{result_path}/{quote(order.order_number, safe='')}"
            f"?result=pending&attempt={attempt + 1}"
        )
        response.headers["Refresh"] = f"{_PAYMENT_RESULT_REFRESH_SECONDS}; url={next_url}"
    return response


def _render_change_cancel_page(
    request: Request, db: Session, *, state: str, token: str = "", change: Any = None
) -> HTMLResponse:
    settings = request.app.state.settings
    response = render_no_cache(
        request=request,
        name="admin/cancel_account_change.html",
        context={
            "store_cfg": store_config_service.get_store_settings_snapshot(db, settings=settings),
            "state": state,
            "token": token,
            "previous_label": change.previous_label if change is not None else None,
        },
    )
    if state == "invalid":
        response.status_code = status.HTTP_404_NOT_FOUND
    return response


@router.get("/pagamentos/cancelar-troca", response_class=HTMLResponse)
def account_change_cancel_page(
    request: Request,
    token: str = Query(default="", max_length=1024),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Link do dono. Abrir nao cancela nada: leitores de e-mail visitam links sozinhos."""
    change = mercadopago_account.find_change_by_cancel_token(db, request.app.state.settings, token)
    if change is None:
        return _render_change_cancel_page(request, db, state="invalid")
    state = "confirm" if change.status == "pending" else change.status
    return _render_change_cancel_page(request, db, state=state, token=token, change=change)


@router.post("/pagamentos/cancelar-troca", response_class=HTMLResponse)
def account_change_cancel_submit(
    request: Request,
    token: str = Form(default="", max_length=1024),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    settings = request.app.state.settings
    change = mercadopago_account.find_change_by_cancel_token(db, settings, token)
    if change is None:
        return _render_change_cancel_page(request, db, state="invalid")
    if change.status == "pending":
        mercadopago_account.cancel_account_change(
            db,
            settings,
            change,
            reason="cancelada pelo dono no link do alerta",
            audit_ctx={
                "request_id": getattr(request.state, "request_id", None),
                "ip_address": request.app.state.resolve_client_ip(request),
            },
        )
    return _render_change_cancel_page(request, db, state=change.status, token=token, change=change)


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
    return render_no_cache(
        request=request,
        name="store/orders.html",
        context={
            **_common_store_context(
                request, db, current_user=current_user, cart_token=cart_token
            ),
            "orders": orders_list.items,
            "simulated_ids": mercadopago_service.simulated_order_ids(
                db, [o.id for o in orders_list.items]
            ),
            "reviewable": review_service.reviewable_products(db, user_id=current_user.id),
            "accepts_reminders": has_consent(db, user_id=current_user.id),
            "account_phone": mask_phone(current_user.phone),
            "account_phone_verified": current_user.phone_verified_at is not None,
            "account_uses_app": uses_authenticator(current_user),
            "mp_order": (mp_order or "").strip().upper(),
            "mp_result": (mp_result or "").strip().lower(),
        },
    )


@router.get("/pedidos/{order_number}", include_in_schema=False)
def storefront_order_link(
    order_number: str, current_user: User | None = Depends(get_current_user_optional)
) -> RedirectResponse:
    """Link da mensagem de confirmacao: pede o login e abre a lista no pedido certo."""
    number = quote(order_number.strip().upper()[:64], safe="")
    url = f"/pedidos#{number}" if current_user is not None else f"/login?next=/pedidos/{number}"
    return RedirectResponse(url=url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/pedidos/{order_number}/comprovante", response_class=HTMLResponse)
def storefront_order_receipt(
    order_number: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> HTMLResponse:
    if current_user is None:
        return RedirectResponse(url="/login?next=/pedidos", status_code=status.HTTP_303_SEE_OTHER)
    order = order_service.get_order_by_number(db, order_number=order_number, user=current_user)
    if order.status == "cancelled" or order.payment_status not in {"paid", "pay_on_pickup", "simulated_paid"}:
        return RedirectResponse(url="/pedidos", status_code=status.HTTP_303_SEE_OTHER)
    customer_name = db.scalar(select(Order.recipient_name).where(Order.id == order.id))
    return render_no_cache(
        request=request,
        name="store/receipt.html",
        context={
            **_common_store_context(request, db, current_user=current_user, cart_token=cart_token),
            "order": order,
            "customer_name": customer_name or current_user.full_name,
        },
    )


def _reservation_delivery(db: Session, user: User | None) -> dict[str, Any]:
    return {
        "default_address": _delivery_address_of(_customer_of(db, user)),
        "shipping_by_cep": cart_service.db_has_zones(db),
    }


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
    mp_checkout = mercadopago_connection.is_mercadopago_checkout_ready(db)
    return render_no_cache(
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
            **_reservation_delivery(db, current_user),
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
    mp_checkout = mercadopago_connection.is_mercadopago_checkout_ready(db)
    return render_no_cache(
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
            **_reservation_delivery(db, current_user),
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


def _after_panel_login(retirada: str | None) -> str:
    """O botao "Dar baixa" do WhatsApp continua na reserva depois do login. So aceita um codigo de reserva."""
    if retirada and re.fullmatch(r"RES-[0-9]{8}-[A-Z0-9]{4,8}", retirada):
        return f"/admin?tab=orders&retirada={retirada}"
    return "/admin"


@router.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(
    request: Request,
    retirada: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    if (
        current_user is not None
        and current_user.totp_verified
        and rbac_service.is_panel_role(current_user.role)
    ):
        return RedirectResponse(url=_after_panel_login(retirada), status_code=status.HTTP_303_SEE_OTHER)
    settings = getattr(request.app.state, "settings", None)
    store_cfg = store_config_service.get_store_settings_snapshot(db, settings=settings)
    resp = render_no_cache(
        request=request,
        name="admin/login.html",
        context={
            "next_url": _after_panel_login(retirada),
            "needs_admin_setup": not auth_service.has_admin_user(db),
            "needs_setup_code": settings is not None and settings.admin_setup_code_required,
            "store_cfg": store_cfg,
        },
    )
    if current_user is None and settings is not None:
        resp.delete_cookie(key=settings.session_cookie_name, path="/")
        resp.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")
    return resp


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard_page(
    request: Request,
    retirada: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> HTMLResponse:
    settings = getattr(request.app.state, "settings", None)
    if current_user is None or not current_user.totp_verified:
        after = _after_panel_login(retirada)
        login = "/admin/login" if after == "/admin" else f"/admin/login?retirada={retirada}"
        redir = RedirectResponse(url=login, status_code=status.HTTP_303_SEE_OTHER)
        if settings is not None:
            redir.delete_cookie(key=settings.session_cookie_name, path="/")
        redir.delete_cookie(key=WEBSITE_2FA_COOKIE_NAME, path="/")
        return redir
    if not rbac_service.is_panel_role(current_user.role):
        raise AuthorizationError("Só o administrador pode abrir o painel.")

    rag_status = request.app.state.rag_service.get_status(db)
    pending_handoffs = int(
        db.scalar(select(func.count(HumanHandoff.id)).where(HumanHandoff.status != "resolved")) or 0
    )
    store_cfg = store_config_service.get_store_settings_snapshot(
        db, settings=getattr(request.app.state, "settings", None)
    )
    return render_no_cache(
        request=request,
        name="admin/dashboard.html",
        context={
            "admin_user": current_user,
            "is_store_admin": rbac_service.is_admin_role(current_user.role),
            "ai_images_on": store_config_service.is_ai_image_generation_enabled(db),
            "can_open_settings": rbac_service.user_has_permission(current_user, "store.manage"),
            "rag_status": rag_status,
            "pending_handoffs": pending_handoffs,
            "store_cfg": store_cfg,
        },
    )
