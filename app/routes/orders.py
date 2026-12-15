"""Rotas autenticadas de checkout simulado e historico de pedidos."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Response, status
from sqlalchemy.orm import Session

from app.database.models import User
from app.database.session import get_db
from app.routes.deps import CART_COOKIE_NAME, get_current_user, get_optional_cart_token
from app.schemas.order import CheckoutRequest, OrderListResponse, OrderResponse
from app.services import order_service

router = APIRouter(prefix="/api/v1", tags=["Checkout & Orders"])


@router.post(
    "/checkout",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Complete simulated checkout (authentication required)",
)
def checkout(
    payload: CheckoutRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> OrderResponse:
    order = order_service.perform_simulated_checkout(
        db,
        user=current_user,
        cart_token=cart_token,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    # Clear old cart cookie so subsequent browsing initializes a fresh active cart
    response.delete_cookie(key=CART_COOKIE_NAME, path="/")
    return order


@router.get(
    "/orders",
    response_model=OrderListResponse,
    summary="List orders belonging to the authenticated user",
)
def list_orders(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> OrderListResponse:
    return order_service.list_user_orders(db, user=current_user)


@router.get(
    "/orders/{order_number}",
    response_model=OrderResponse,
    summary="Get order details by order number (owner or admin only)",
)
def get_order(
    order_number: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> OrderResponse:
    return order_service.get_order_by_number(db, order_number=order_number, user=current_user)
