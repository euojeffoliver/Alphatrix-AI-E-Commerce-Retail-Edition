"""Rotas publicas do carrinho de compras (aceita visitantes sem login)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Cart, User
from app.database.session import get_db
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.schemas.cart import (
    CartItemAddRequest,
    CartItemUpdateRequest,
    CartOnRequestRequest,
    CartResponse,
    QuoteRequest,
    QuoteResponse,
)
from app.services import cart_service
from app.services.campaign_coupon_service import coupon_for_cart
from app.services.pricing_service import price_order

router = APIRouter(prefix="/api/v1/cart", tags=["Cart"])


def _attach_cart_headers(response: Response, cart_token: str, settings: Settings) -> None:
    response.headers[CART_HEADER_NAME] = cart_token
    response.set_cookie(
        key=CART_COOKIE_NAME,
        value=cart_token,
        max_age=settings.session_max_age_seconds * 7,
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/",
    )


def _cart_response(db: Session, cart: Cart, user: User | None) -> CartResponse:
    """Carrinho com o desconto da campanha. O cupom pessoal nasce aqui, no primeiro item."""
    payload = cart_service.serialize_cart(cart, db)
    if not payload.items:
        return payload
    coupon = coupon_for_cart(
        db,
        user=user,
        subtotal=payload.subtotal,
        ignore_orders=[order.id for order in cart_service.list_unpaid_cart_orders(db, cart.id)],
    )
    if coupon is not None:
        payload.campaign_coupon = coupon
        payload.total_amount -= coupon.discount
    return payload


@router.get("", response_model=CartResponse)
def get_cart(
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_cart_to_show(db, cart_token=cart_token, user=current_user)
    _attach_cart_headers(response, cart.session_token, settings)
    return _cart_response(db, cart, current_user)


@router.post("/quote", response_model=QuoteResponse)
def quote_cart(
    payload: QuoteRequest,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> QuoteResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    pricing = price_order(
        db,
        subtotal=cart_service.serialize_cart(cart).subtotal,
        is_store_pickup=payload.fulfillment_mode == "store_pickup",
        cep=payload.cep,
        coupon_code=payload.coupon_code,
        customer=current_user,
        ignore_orders=[order.id for order in cart_service.list_unpaid_cart_orders(db, cart.id)],
    )
    return QuoteResponse(
        subtotal=pricing.subtotal,
        discount=pricing.discount,
        shipping_fee=pricing.shipping_fee,
        total=pricing.total,
        coupon_code=pricing.coupon_code,
    )


@router.post("/items", response_model=CartResponse)
def add_cart_item(
    payload: CartItemAddRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    updated_cart = cart_service.add_item_to_cart(
        db,
        cart=cart,
        product_id=payload.product_id,
        quantity=payload.quantity,
    )
    _attach_cart_headers(response, updated_cart.session_token, settings)
    return _cart_response(db, updated_cart, current_user)


@router.post("/on-request", response_model=CartResponse)
def add_on_request_item(
    payload: CartOnRequestRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    """Encomenda feita no chat da loja, sem gastar IA. O pagamento segue pelo checkout de sempre."""
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    updated_cart = cart_service.put_on_request_in_cart(
        db, cart=cart, product_id=payload.product_id, quantity=payload.quantity, note=payload.note
    )
    _attach_cart_headers(response, updated_cart.session_token, settings)
    return _cart_response(db, updated_cart, current_user)


@router.patch("/items/{product_id}", response_model=CartResponse)
def update_cart_item(
    product_id: int,
    payload: CartItemUpdateRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    updated_cart = cart_service.update_cart_item_quantity(
        db,
        cart=cart,
        product_id=product_id,
        quantity=payload.quantity,
    )
    _attach_cart_headers(response, updated_cart.session_token, settings)
    return _cart_response(db, updated_cart, current_user)


@router.delete("/items/{product_id}", response_model=CartResponse)
def delete_cart_item(
    product_id: int,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    updated_cart = cart_service.remove_item_from_cart(db, cart=cart, product_id=product_id)
    _attach_cart_headers(response, updated_cart.session_token, settings)
    return _cart_response(db, updated_cart, current_user)


@router.delete("", response_model=CartResponse)
def clear_cart(
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    cleared = cart_service.clear_cart(db, cart=cart)
    _attach_cart_headers(response, cleared.session_token, settings)
    return _cart_response(db, cleared, current_user)
