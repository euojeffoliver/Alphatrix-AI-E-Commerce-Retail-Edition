"""Rotas autenticadas de checkout (retirada / Mercado Pago Sandbox) e historico de pedidos."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Order, User
from app.database.session import get_db
from app.exceptions import AuthorizationError, ResourceNotFoundError
from app.routes.deps import (
    CART_COOKIE_NAME,
    get_app_settings,
    get_current_user,
    get_current_user_optional,
    get_optional_cart_token,
)
from app.schemas.order import CheckoutRequest, OrderListResponse, OrderResponse
from app.services import mercadopago_service, operations_service, order_service
from app.services.rbac_service import is_admin_role


def _canonical_base_url(request: Request, settings: Settings) -> str:
    """Usa dominio canonico configurado em producao para evitar envenenamento via cabecalho Host."""
    domain = (settings.app_domain or "").strip()
    if settings.app_env == "production" and domain:
        return f"https://{domain.rstrip('/')}"
    return str(request.base_url).rstrip("/")

router = APIRouter(prefix="/api/v1", tags=["Checkout & Orders"])


class MercadoPagoSandboxSimulateRequest(BaseModel):
    decision: Literal["approved", "rejected", "cancelled"] = Field(default="approved")
    payment_method: str = Field(default="pix", min_length=2, max_length=32)


class ReservationPayRequest(BaseModel):
    customer_name: str | None = Field(default=None, max_length=160)
    customer_phone: str | None = Field(default=None, max_length=32)
    payment_method: Literal["mercadopago_sandbox", "mercadopago_pix"] = Field(
        default="mercadopago_sandbox"
    )


@router.post(
    "/checkout",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Complete checkout (store pickup or Mercado Pago Sandbox; authentication required)",
)
def checkout(
    request: Request,
    payload: CheckoutRequest,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(get_current_user),
    cart_token: str | None = Depends(get_optional_cart_token),
) -> OrderResponse:
    base_url = _canonical_base_url(request, settings)
    order = order_service.perform_simulated_checkout(
        db,
        user=current_user,
        cart_token=cart_token,
        payload=payload,
        idempotency_key=idempotency_key,
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
        mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
        back_base_url=base_url,
        notification_url=f"{base_url}/api/v1/webhooks/mercadopago",
        settings=settings,
    )
    # Clear old cart cookie so subsequent browsing initializes a fresh active cart
    response.delete_cookie(key=CART_COOKIE_NAME, path="/")
    return order


@router.post(
    "/orders/{order_number}/mercadopago/simulate",
    summary="Execute Sandbox payment simulation decision for owner's pending order",
)
def simulate_mercadopago_order_payment(
    order_number: str,
    payload: MercadoPagoSandboxSimulateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    clean_num = order_number.strip().upper()
    order = db.scalar(select(Order).where(Order.order_number == clean_num))
    if order is None:
        raise ResourceNotFoundError(f"Order '{order_number}' not found")
    if order.user_id != current_user.id and not is_admin_role(current_user.role):
        raise AuthorizationError("Você não tem permissão para pagar ou alterar este pedido.")
    return mercadopago_service.reconcile_mercadopago_payment(
        db,
        settings,
        external_reference=clean_num,
        local_simulation_status=payload.decision,
        local_payment_method=payload.payment_method,
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
        mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
    )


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
    "/reservations/lookup",
    summary="Consult an avulso product reservation status without login",
)
def lookup_avulso_reservation(
    code: str | None = None,
    phone: str | None = None,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> dict[str, Any]:
    return operations_service.lookup_reservation_logic(
        db,
        reservation_code=code,
        customer_phone=phone,
        raise_if_missing=False,
        mask_pii=True,
        requesting_user=current_user,
    )


@router.get(
    "/reservations/{reservation_code}",
    summary="Inspect avulso reservation details and countdown timer",
)
def get_avulso_reservation(
    reservation_code: str,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_current_user_optional),
) -> dict[str, Any]:
    return operations_service.lookup_reservation_logic(
        db,
        reservation_code=reservation_code,
        raise_if_missing=True,
        mask_pii=True,
        requesting_user=current_user,
    )


@router.post(
    "/reservations/{reservation_code}/pay",
    summary="Pay online for an active avulso reservation (customer account required)",
)
def pay_avulso_reservation_online(
    reservation_code: str,
    payload: ReservationPayRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    current_user: User = Depends(get_current_user),
) -> dict[str, Any]:
    base_url = _canonical_base_url(request, settings)
    return operations_service.convert_reservation_to_online_order(
        db,
        reservation_code=reservation_code,
        user=current_user,
        customer_name=payload.customer_name,
        customer_phone=payload.customer_phone,
        payment_method=payload.payment_method,
        mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
        back_base_url=base_url,
        notification_url=f"{base_url}/api/v1/webhooks/mercadopago",
        settings=settings,
    )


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
