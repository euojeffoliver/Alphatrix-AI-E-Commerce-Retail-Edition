"""Rotas do painel: calendario, cupons, frete por CEP, lembretes, reposicao, avaliacoes e saude."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import null, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import (
    Coupon,
    Inventory,
    NotificationDispatchLog,
    PaymentRefund,
    Product,
    ShippingZone,
    User,
)
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.admin_accounts import require_security_unlocked
from app.routes.deps import (
    audit_context,
    get_app_settings,
    require_permission,
    require_website_stepup_2fa,
)
from app.services.human_pause import HUMAN_PAUSE_DEFAULTS, HUMAN_PAUSE_KEY
from app.services.mercadopago_account import as_utc
from app.services import log_explainer, offsite_backup_service, review_service
from app.services.backup_service import list_backups
from app.services.operations import calendar
from app.services.operations.deliveries import (
    cancel_delivery_logic,
    reschedule_delivery_logic,
    schedule_delivery_logic,
)
from app.services.order_admin_service import sold_quantities
from app.services.order_messages import ORDER_NOTICES_DEFAULTS, ORDER_NOTICES_KEY
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.pickup_deadline_service import PICKUP_DEADLINE_DEFAULTS, PICKUP_DEADLINE_KEY
from app.services.pricing_service import coupon_uses, format_cep, normalize_cep
from app.services.notice_pace import REPLY_DEPARTMENT, line_summary
from app.services.staff_notifications import IN_DOUBT, never_went_out
from app.services.store_maintenance import REMINDER_DEFAULTS, REMINDERS_KEY
from app.timezone_utils import now_brasilia

router = APIRouter(prefix="/api/v1/admin/store", tags=["Admin Store"])

_read = require_permission("operations.read")
_write = require_permission("operations.write")
# Regras de venda ficam atras da porta de Configuracoes
_manage = require_website_stepup_2fa


def _audit(db: Session, request: Request, user: User, action: str, entity: str, entity_id: Any, data: Any) -> None:
    record_audit_log(
        db,
        action=action,
        entity_type=entity,
        entity_id=entity_id,
        actor_user=user,
        actor_channel="admin_web",
        after_data=data,
        **audit_context(request),
    )


# Calendario


class CalendarSlot(BaseModel):
    start: datetime


class CalendarBooking(CalendarSlot):
    company_name: str = Field(..., min_length=2, max_length=120)
    driver_name: str | None = Field(default=None, max_length=120)
    item_quantity: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=300)


class CalendarBlock(CalendarSlot):
    reason: str | None = Field(default=None, max_length=200)


@router.get("/calendar")
def get_calendar(
    day: date | None = Query(default=None), db: Session = Depends(get_db), _user: User = Depends(_read)
) -> dict[str, Any]:
    return calendar.week_view(db, day=day or now_brasilia().date())


def _transports(request: Request) -> dict[str, Any]:
    state = request.app.state
    return {
        "google_transport": getattr(state, "google_http_transport", None),
        "wuzapi_transport": getattr(state, "wuzapi_http_transport", None),
    }


@router.post("/calendar", status_code=status.HTTP_201_CREATED)
def create_booking(
    payload: CalendarBooking,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(_write),
) -> dict[str, Any]:
    _refuse_past(payload.start)
    result = schedule_delivery_logic(
        db,
        scheduled_start=payload.start,
        company_name=payload.company_name,
        driver_name=payload.driver_name,
        item_quantity=payload.item_quantity,
        notes=payload.notes,
        settings=settings,
        requesting_user=user,
        **_transports(request),
    )
    return {"id": result["delivery_id"]}


@router.post("/calendar/blocks", status_code=status.HTTP_201_CREATED)
def create_block(
    payload: CalendarBlock, db: Session = Depends(get_db), _user: User = Depends(_write)
) -> dict[str, Any]:
    _refuse_past(payload.start)
    return {"id": calendar.block_slot(db, start=payload.start, reason=payload.reason).id}


@router.delete("/calendar/blocks/{block_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_block(block_id: int, db: Session = Depends(get_db), _user: User = Depends(_write)) -> Response:
    calendar.unblock_slot(db, block_id=block_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/calendar/{delivery_id}")
def move_booking(
    delivery_id: int,
    payload: CalendarSlot,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(_write),
) -> dict[str, Any]:
    _refuse_past(payload.start)
    result = reschedule_delivery_logic(
        db,
        delivery_id=delivery_id,
        new_scheduled_start=payload.start,
        settings=settings,
        requesting_user=user,
        **_transports(request),
    )
    return {"id": result["delivery_id"]}


@router.delete("/calendar/{delivery_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_booking(
    delivery_id: int, request: Request, db: Session = Depends(get_db), _user: User = Depends(_write)
) -> Response:
    cancel_delivery_logic(db, delivery_id=delivery_id, reason="cancelado no painel", **_transports(request))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _refuse_past(start: datetime) -> None:
    if start.replace(tzinfo=None) < now_brasilia().replace(tzinfo=None):
        raise DomainValidationError("Escolha um horário que ainda não passou.")


# Cupons e frete


class CouponRequest(BaseModel):
    code: str = Field(..., min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_-]+$")
    kind: Literal["percent", "fixed"]
    value: Decimal = Field(..., gt=0, max_digits=10, decimal_places=2)
    min_subtotal: Decimal = Field(default=Decimal("0"), ge=0, max_digits=10, decimal_places=2)
    max_uses: int | None = Field(default=None, ge=1, le=1_000_000)
    max_uses_per_customer: int | None = Field(default=1, ge=1, le=1_000)
    expires_on: date | None = None

    @model_validator(mode="after")
    def _check_percent(self) -> CouponRequest:
        if self.kind == "percent" and self.value > 90:
            raise ValueError("O desconto máximo é de 90%.")
        return self


class ActiveRequest(BaseModel):
    is_active: bool


class ZoneRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    cep_start: int
    cep_end: int
    fee: Decimal = Field(..., ge=0, max_digits=10, decimal_places=2)
    free_above: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)

    @field_validator("cep_start", "cep_end", mode="before")
    @classmethod
    def _parse_cep(cls, value: object) -> int:
        number = normalize_cep(str(value))
        if number is None:
            raise ValueError("CEP deve ter 8 números.")
        return number

    @model_validator(mode="after")
    def _check_range(self) -> ZoneRequest:
        if self.cep_end < self.cep_start:
            raise ValueError("O CEP final deve ser maior que o inicial.")
        return self


def _coupon_payload(db: Session, coupon: Coupon) -> dict[str, Any]:
    return {
        "id": coupon.id,
        "code": coupon.code,
        "kind": coupon.kind,
        "value": float(coupon.value),
        "min_subtotal": float(coupon.min_subtotal),
        "max_uses": coupon.max_uses,
        "max_uses_per_customer": coupon.max_uses_per_customer,
        "uses": coupon_uses(db, coupon.code),
        "expires_at": coupon.expires_at.isoformat() if coupon.expires_at else None,
        "is_active": coupon.is_active,
    }


@router.get("/coupons")
def list_coupons(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> list[dict[str, Any]]:
    # Os pessoais de campanha sao milhares e quem manda neles e a propria campanha
    rows = db.scalars(select(Coupon).where(Coupon.campaign_id.is_(None)).order_by(Coupon.id.desc()))
    return [_coupon_payload(db, c) for c in rows]


@router.post("/coupons", status_code=status.HTTP_201_CREATED)
def create_coupon(
    payload: CouponRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    expires_at = None
    if payload.expires_on is not None:
        if payload.expires_on < now_brasilia().date():
            raise DomainValidationError("A validade não pode ser uma data que já passou.")
        # Vale ate o fim do dia escolhido
        expires_at = now_brasilia().replace(
            year=payload.expires_on.year,
            month=payload.expires_on.month,
            day=payload.expires_on.day,
            hour=23,
            minute=59,
            second=59,
        )
    coupon = Coupon(
        code=payload.code.upper(),
        kind=payload.kind,
        value=payload.value,
        min_subtotal=payload.min_subtotal,
        max_uses=payload.max_uses,
        # Com None o banco usaria o padrao (1); null() grava "sem limite"
        max_uses_per_customer=payload.max_uses_per_customer or null(),
        expires_at=expires_at,
    )
    db.add(coupon)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise DomainValidationError("Já existe um cupom com este código.") from exc
    _audit(db, request, user, "coupon.created", "coupon", coupon.code, payload.model_dump(mode="json"))
    db.commit()
    return _coupon_payload(db, coupon)


@router.patch("/coupons/{coupon_id}")
def toggle_coupon(
    coupon_id: int,
    payload: ActiveRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(_manage),
) -> dict[str, Any]:
    coupon = db.get(Coupon, coupon_id)
    if coupon is None or coupon.campaign_id is not None:
        raise ResourceNotFoundError("Cupom não encontrado.")
    coupon.is_active = payload.is_active
    _audit(db, request, user, "coupon.toggled", "coupon", coupon.code, payload.model_dump())
    db.commit()
    return _coupon_payload(db, coupon)


def _zone_payload(zone: ShippingZone) -> dict[str, Any]:
    return {
        "id": zone.id,
        "name": zone.name,
        "cep_start": format_cep(zone.cep_start),
        "cep_end": format_cep(zone.cep_end),
        "fee": float(zone.fee),
        "free_above": float(zone.free_above) if zone.free_above is not None else None,
    }


@router.get("/shipping-zones")
def list_zones(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> list[dict[str, Any]]:
    return [_zone_payload(z) for z in db.scalars(select(ShippingZone).order_by(ShippingZone.cep_start))]


@router.post("/shipping-zones", status_code=status.HTTP_201_CREATED)
def create_zone(
    payload: ZoneRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    zone = ShippingZone(**payload.model_dump())
    db.add(zone)
    db.flush()
    _audit(db, request, user, "shipping_zone.created", "shipping_zone", zone.id, payload.model_dump(mode="json"))
    db.commit()
    return _zone_payload(zone)


@router.delete("/shipping-zones/{zone_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_zone(
    zone_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> Response:
    zone = db.get(ShippingZone, zone_id)
    if zone is None:
        raise ResourceNotFoundError("Faixa de CEP não encontrada.")
    _audit(db, request, user, "shipping_zone.deleted", "shipping_zone", zone.id, _zone_payload(zone))
    db.delete(zone)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Lembretes


class RemindersRequest(BaseModel):
    payment_reminder: bool
    abandoned_cart: bool
    abandoned_cart_hours: int = Field(..., ge=1, le=120)
    repurchase: bool
    low_stock_alert: bool


class RepurchaseRequest(BaseModel):
    days: int | None = Field(default=None, ge=3, le=365)


@router.get("/reminders")
def get_reminders(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> dict[str, Any]:
    return get_panel_setting(db, REMINDERS_KEY, REMINDER_DEFAULTS)


@router.put("/reminders")
def save_reminders(
    payload: RemindersRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    set_panel_setting(db, REMINDERS_KEY, payload.model_dump(), actor=user)
    _audit(db, request, user, "reminders.saved", "app_setting", REMINDERS_KEY, payload.model_dump())
    db.commit()
    return get_panel_setting(db, REMINDERS_KEY, REMINDER_DEFAULTS)


# Mensagens do pedido


class OrderNoticesRequest(BaseModel):
    shipped: bool
    delivered: bool


@router.get("/order-notices")
def get_order_notices(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> dict[str, Any]:
    return get_panel_setting(db, ORDER_NOTICES_KEY, ORDER_NOTICES_DEFAULTS)


@router.put("/order-notices")
def save_order_notices(
    payload: OrderNoticesRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    set_panel_setting(db, ORDER_NOTICES_KEY, payload.model_dump(), actor=user)
    _audit(db, request, user, "order_notices.saved", "app_setting", ORDER_NOTICES_KEY, payload.model_dump())
    db.commit()
    return payload.model_dump()


# Pausa da IA no atendimento humano


class HumanPauseRequest(BaseModel):
    hours: int = Field(..., ge=2, le=12)


@router.get("/human-pause")
def get_human_pause(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> dict[str, Any]:
    return get_panel_setting(db, HUMAN_PAUSE_KEY, HUMAN_PAUSE_DEFAULTS)


@router.put("/human-pause")
def save_human_pause(
    payload: HumanPauseRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    set_panel_setting(db, HUMAN_PAUSE_KEY, payload.model_dump(), actor=user)
    _audit(db, request, user, "human_pause.saved", "app_setting", HUMAN_PAUSE_KEY, payload.model_dump())
    db.commit()
    return payload.model_dump()


# Prazo e limite de quem paga na retirada


class PickupDeadlineRequest(BaseModel):
    days: int = Field(..., ge=1, le=60)
    max_open: int | None = Field(default=None, ge=1, le=50)


@router.get("/pickup-deadline")
def get_pickup_deadline(db: Session = Depends(get_db), _user: User = Depends(_manage)) -> dict[str, Any]:
    return get_panel_setting(db, PICKUP_DEADLINE_KEY, PICKUP_DEADLINE_DEFAULTS)


@router.put("/pickup-deadline")
def save_pickup_deadline(
    payload: PickupDeadlineRequest, request: Request, db: Session = Depends(get_db), user: User = Depends(_manage)
) -> dict[str, Any]:
    values = payload.model_dump(exclude_none=True)
    set_panel_setting(db, PICKUP_DEADLINE_KEY, values, actor=user)
    _audit(db, request, user, "pickup_deadline.saved", "app_setting", PICKUP_DEADLINE_KEY, values)
    db.commit()
    return get_panel_setting(db, PICKUP_DEADLINE_KEY, PICKUP_DEADLINE_DEFAULTS)


# Reposicao

_SALES_WINDOW_DAYS = 30
_COVER_DAYS = 30


@router.get("/restock")
def get_restock(db: Session = Depends(get_db), _user: User = Depends(_read)) -> dict[str, Any]:
    sold = sold_quantities(db, days=_SALES_WINDOW_DAYS)
    repurchase = get_panel_setting(db, REMINDERS_KEY, REMINDER_DEFAULTS)["repurchase_days"]
    items = []
    for product in db.scalars(
        select(Product).options(joinedload(Product.inventory)).where(Product.is_active.is_(True))
    ):
        inventory: Inventory | None = product.inventory
        if inventory is None:
            continue
        quantity = sold.get(product.id, 0)
        available = inventory.sellable_quantity
        # Vender o mesmo que no ultimo mes e ainda sobrar o estoque minimo
        target = quantity * _COVER_DAYS / _SALES_WINDOW_DAYS + inventory.min_stock_level
        items.append(
            {
                "product_id": product.id,
                "sku": product.sku,
                "name": product.name,
                "available": available,
                "minimum": inventory.min_stock_level,
                "sold": quantity,
                "days_left": int(available * _SALES_WINDOW_DAYS / quantity) if quantity else None,
                "suggested": max(0, round(target - available)),
                "is_low": available <= inventory.min_stock_level,
                "repurchase_days": repurchase.get(str(product.id)),
            }
        )
    items.sort(key=lambda i: (i["suggested"] == 0, i["days_left"] if i["days_left"] is not None else 9999, i["name"]))
    return {"window_days": _SALES_WINDOW_DAYS, "items": items}


@router.put("/restock/{product_id}/repurchase")
def set_repurchase(
    product_id: int, payload: RepurchaseRequest, db: Session = Depends(get_db), user: User = Depends(require_permission("store.manage"))
) -> dict[str, Any]:
    if db.get(Product, product_id) is None:
        raise ResourceNotFoundError("Produto não encontrado.")
    current = dict(get_panel_setting(db, REMINDERS_KEY, REMINDER_DEFAULTS)["repurchase_days"])
    if payload.days is None:
        current.pop(str(product_id), None)
    else:
        current[str(product_id)] = payload.days
    set_panel_setting(db, REMINDERS_KEY, {"repurchase_days": current}, actor=user)
    db.commit()
    return {"product_id": product_id, "repurchase_days": payload.days}


# Avaliacoes


class ModerationRequest(BaseModel):
    status: Literal["approved", "rejected"]


@router.get("/reviews")
def get_reviews(
    status_filter: Literal["pending", "approved", "rejected"] = Query(default="pending", alias="status"),
    db: Session = Depends(get_db),
    _user: User = Depends(_read),
) -> list[dict[str, Any]]:
    return review_service.list_reviews(db, status=status_filter)


@router.patch("/reviews/{review_id}")
def moderate(
    review_id: int,
    payload: ModerationRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(_write),
) -> dict[str, Any]:
    review = review_service.moderate_review(db, review_id=review_id, status=payload.status)
    _audit(db, request, user, f"review.{payload.status}", "product_review", review.id, payload.model_dump())
    db.commit()
    return {"id": review.id, "status": review.status}


# Saude do sistema


def _who_or_what(log: NotificationDispatchLog) -> str | None:
    """Na resposta de conversa o codigo e do WhatsApp e nao ajuda: o final do telefone diz quem conferir."""
    if log.department != REPLY_DEPARTMENT:
        return log.reference_code
    digits = "".join(ch for ch in log.recipient_phone or "" if ch.isdigit())
    return f"Cliente com telefone final {digits[-4:]}" if len(digits) >= 8 else "Conversa com cliente"


@router.get("/system-health")
def get_system_health(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_security_unlocked),
) -> dict[str, Any]:
    failed = db.scalars(
        select(NotificationDispatchLog)
        .where(never_went_out())
        .order_by(NotificationDispatchLog.id.desc())
        .limit(20)
    ).all()
    stuck = db.scalars(select(PaymentRefund).where(PaymentRefund.status == "processing")).all()
    backups = list_backups(settings)
    return {
        "failed_messages": [
            {
                "event_type": log.event_type,
                "reference": _who_or_what(log),
                "status": log.status,
                "in_doubt": log.status == "failed" and log.error_message == IN_DOUBT,
                "created_at": as_utc(log.created_at).isoformat(),
            }
            for log in failed
        ],
        "message_line": line_summary(db, settings),
        "refunds_without_answer": len(stuck),
        "last_backup": (
            {
                "name": backups[0].name,
                "created_at": datetime.fromtimestamp(backups[0].stat().st_mtime).astimezone().isoformat(),
                "size_mb": round(backups[0].stat().st_size / 1_048_576, 2),
            }
            if backups
            else None
        ),
        "backups": len(backups),
        "offsite": offsite_backup_service.overview(db, settings),
    }


# Logs

LogPeriod = Literal["today", "yesterday", "7days"]


@router.get("/logs")
def get_explained_logs(
    period: LogPeriod = "today",
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_security_unlocked),
) -> dict[str, Any]:
    return log_explainer.overview(settings, period)


@router.get("/logs/records")
def get_log_records(
    period: LogPeriod = "today",
    level: Literal["all", "problems", "errors"] = "all",
    search: str = Query(default="", max_length=100),
    event: str | None = Query(default=None, max_length=80),
    page: int = Query(default=1, ge=1, le=10_000),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_security_unlocked),
) -> dict[str, Any]:
    return log_explainer.records(settings, period=period, level=level, search=search, event=event, page=page)
