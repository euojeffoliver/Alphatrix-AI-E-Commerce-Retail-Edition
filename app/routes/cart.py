"""Rotas publicas do carrinho de compras (aceita visitantes sem login)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.routes.deps import (
    CART_COOKIE_NAME,
    CART_HEADER_NAME,
    get_app_settings,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.schemas.cart import CartItemAddRequest, CartItemUpdateRequest, CartResponse
from app.services import cart_service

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


@router.get(
    "",
    response_model=CartResponse,
    summary="Get or initialize the active shopping cart",
)
def get_cart(
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User | None = Depends(get_current_user_optional),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> CartResponse:
    cart = cart_service.get_or_create_active_cart(db, cart_token=cart_token, user=current_user)
    _attach_cart_headers(response, cart.session_token, settings)
    return cart_service.serialize_cart(cart)


@router.post(
    "/items",
    response_model=CartResponse,
    summary="Add a product to the shopping cart (no login required)",
)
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
    return cart_service.serialize_cart(updated_cart)


@router.patch(
    "/items/{product_id}",
    response_model=CartResponse,
    summary="Update item quantity in the shopping cart (0 removes item)",
)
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
    return cart_service.serialize_cart(updated_cart)


@router.delete(
    "/items/{product_id}",
    response_model=CartResponse,
    summary="Remove a product from the shopping cart",
)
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
    return cart_service.serialize_cart(updated_cart)


@router.delete(
    "",
    response_model=CartResponse,
    summary="Clear all items from the shopping cart",
)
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
    return cart_service.serialize_cart(cleared)
