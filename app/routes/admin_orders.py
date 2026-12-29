"""Rotas do painel para pedidos: lista, andamento, estorno com 2FA, separacao, retirada e relatorio."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.routes.deps import (
    audit_context,
    get_app_settings,
    require_admin,
    require_fresh_second_factor,
    require_permission,
)
from app.services import order_admin_service as orders
from app.services.courier_delivery import choose_courier
from app.services.operations.pickups import hand_over_reservation
from app.services.refund_service import close_stuck_refund, refund_order, refund_to_close, validate_refund_request
from app.timezone_utils import now_brasilia

router = APIRouter(prefix="/api/v1/admin", tags=["Admin Orders"])


class OrderStatusUpdateRequest(BaseModel):
    status: str = Field(..., min_length=2, max_length=32)
    notify_customer: bool = Field(default=True)
    # Quem leva a entrega, escolhido junto com "Em preparacao"
    courier_id: int | None = Field(default=None, ge=1)


class ChooseCourierRequest(BaseModel):
    courier_id: int = Field(..., ge=1)
    # Quem a tela mostrava; vazio quando ninguem estava com a entrega
    replaces: int | None = Field(default=None, ge=1)


class HandOverRequest(BaseModel):
    payment_method: str = Field(..., min_length=2, max_length=32)


class RefundRequest(BaseModel):
    """Estorno: o codigo 2FA e exigido em cada pedido, mesmo com a sessao aberta."""

    code: str = Field(..., min_length=6, max_length=32)
    reason: str = Field(..., min_length=5, max_length=300)
    amount: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    # O estorno sem resposta que a tela mostrava; vazio e um estorno novo
    repeat_id: int | None = Field(default=None, ge=1)

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) < 5:
            raise ValueError("Explique o motivo do estorno.")
        return cleaned


class CloseRefundRequest(BaseModel):
    """Fim de um estorno parado: a pessoa conferiu e diz se o dinheiro voltou."""

    code: str = Field(..., min_length=6, max_length=32)
    returned: bool
    outside: bool = False


def _transports(request: Request) -> dict[str, Any]:
    return {
        "wuzapi_transport": getattr(request.app.state, "wuzapi_http_transport", None),
        "mp_transport": getattr(request.app.state, "mercadopago_http_transport", None),
    }


@router.get("/orders")
def list_admin_orders(
    status: str | None = Query(default=None, max_length=32),
    search: str | None = Query(default=None, max_length=80),
    page: int = Query(default=1, ge=1, le=10_000),
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    return orders.list_orders(db, status=status, search=search, page=page)


@router.get("/orders-picking-list")
def get_picking_list(
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    return orders.picking_list(db)


@router.get("/orders-report")
def get_sales_report(
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    last = end or now_brasilia().date()
    return orders.sales_report(db, start=start or last - timedelta(days=29), end=last)


@router.get("/orders/{order_number}")
def get_admin_order(
    order_number: str,
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    return orders.serialize_admin_order(db, orders.get_order(db, order_number), detail=True)


@router.put("/orders/{order_number}/courier")
def set_order_courier(
    order_number: str,
    payload: ChooseCourierRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_permission("operations.write")),
) -> dict[str, Any]:
    return choose_courier(
        db,
        settings,
        order=orders.get_order(db, order_number),
        courier_id=payload.courier_id,
        replaces=payload.replaces,
        actor=user,
        wuzapi_transport=_transports(request)["wuzapi_transport"],
        **audit_context(request),
    )


@router.get("/orders/{order_number}/pickup-check")
def get_pickup_check(
    order_number: str,
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    return orders.check_pickup(db, order_number)


@router.get("/pickups")
def list_waiting_pickups(
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    return {"items": orders.waiting_pickups(db)}


@router.post("/reservations/{reservation_code}/hand-over")
def hand_over_store_reservation(
    reservation_code: str,
    payload: HandOverRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("operations.write")),
) -> dict[str, Any]:
    return hand_over_reservation(
        db, reservation_code, payment_method=payload.payment_method, actor=user, audit=audit_context(request)
    )


@router.patch("/orders/{order_number}/status")
def update_admin_order_status(
    order_number: str,
    payload: OrderStatusUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_permission("operations.write")),
) -> dict[str, Any]:
    return orders.change_order_status(
        db,
        settings,
        order=orders.get_order(db, order_number),
        target=payload.status.strip().lower(),
        actor=user,
        actor_channel="admin_web",
        notify=payload.notify_customer,
        courier_id=payload.courier_id,
        audit=audit_context(request),
        **_transports(request),
    )


@router.post("/order-refunds/{order_number}")
def refund_admin_order(
    order_number: str,
    payload: RefundRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    order = orders.get_order(db, order_number)
    # Valor errado nao deve gastar o codigo do autenticador
    validate_refund_request(db, order, payload.amount, repeat_id=payload.repeat_id)
    require_fresh_second_factor(
        request, db, settings, admin_user, payload.code, failed_action="payment.refund_2fa_failed"
    )
    return refund_order(
        db,
        settings,
        order=orders.get_order(db, order_number),
        amount=payload.amount,
        reason=payload.reason,
        repeat_id=payload.repeat_id,
        actor=admin_user,
        audit=audit_context(request),
        **_transports(request),
    )


@router.post("/order-refunds/{order_number}/close")
def close_admin_refund(
    order_number: str,
    payload: CloseRefundRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    refund_to_close(db, orders.get_order(db, order_number))
    require_fresh_second_factor(
        request, db, settings, admin_user, payload.code, failed_action="payment.refund_2fa_failed"
    )
    return close_stuck_refund(
        db,
        settings,
        order=orders.get_order(db, order_number),
        returned=payload.returned,
        outside=payload.outside,
        actor=admin_user,
        audit=audit_context(request),
        **_transports(request),
    )
