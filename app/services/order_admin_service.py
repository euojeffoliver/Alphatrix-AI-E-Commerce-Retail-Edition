"""Pedidos no painel: lista, detalhe, andamento, separacao, conferencia da retirada e relatorio."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import logging
from typing import Any

import httpx
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import AuditLog, Customer, Order, OrderItem, PaymentRefund, User
from app.exceptions import AlphatrixBaseError, DomainValidationError, ResourceNotFoundError
from app.services.mercadopago_service import (
    cancel_order_by_store,
    close_order_preference,
    simulated_order_ids,
)
from app.services.courier_delivery import (
    READY,
    STEPS_WITH_COURIER,
    active_couriers,
    assign,
    courier_names,
    describe_courier,
    needs_courier,
    pick_courier,
    record_ready,
    send_now,
    tell_order_is_over,
)
from app.services.operations.common import phone_search_values
from app.services.operations.pickups import check_reservation_at_counter, waiting_reservations
from app.services.order_messages import buyer_contact, customer_is_told, has_on_request, is_pickup_order
from app.services.order_notice_queue import deliver_notices, queue_order_step
from app.services.pickup_deadline_service import pickup_deadline_from_today
from app.services.refund_service import refund_summary
from app.timezone_utils import now_brasilia, to_brasilia

logger = logging.getLogger(__name__)

# Etapas so da encomenda. No banco o pedido segue "confirmed": quem as separa e a chegada do fornecedor
WAITING_SUPPLIER = "waiting_supplier"
ARRIVED = "arrived"
STATUS_LABELS: dict[str, str] = {
    "pending": "Aguardando pagamento",
    "confirmed": "Confirmado",
    WAITING_SUPPLIER: "Aguardando fornecedor",
    ARRIVED: "Chegou na loja",
    "preparing": "Em preparação",
    "ready_for_pickup": "Pronto para retirada",
    READY: "Pronto, aguardando entregador",
    "shipped": "Saiu para entrega",
    "delivered": "Entregue",
    "cancelled": "Cancelado",
}
PAYMENT_STATUS_LABELS: dict[str, str] = {
    "pending": "Não pago",
    "paid": "Pago",
    "failed": "Não pago",
    "refunded": "Estornado",
    "pay_on_pickup": "Pagar na retirada",
    "simulated_paid": "Pago (simulação)",
}
METHOD_LABELS: dict[str, str] = {
    "mercadopago_sandbox": "Mercado Pago (teste)",
    "mercadopago_checkout": "Mercado Pago",
    "mercadopago_pix": "Pix pelo Mercado Pago",
    "pickup_pix": "Pix na retirada",
    "pickup_card": "Cartão na retirada",
    "pickup_cash": "Dinheiro na retirada",
    "simulated_pix": "Pix",
    "simulated_credit_card": "Cartão",
    "simulated_boleto": "Boleto",
}

REFUND_LABELS: dict[str, str] = {
    "refund_due": "Falta estornar",
    "refund_processing": "Estorno em andamento",
    "partly_refunded": "Estornado em parte",
    "refunded": "Estornado",
}


def _has_refund(status: str) -> Any:
    return (
        select(PaymentRefund.id)
        .where(PaymentRefund.order_id == Order.id, PaymentRefund.status == status)
        .correlate(Order)
        .exists()
    )


# Unica regra do estorno do pedido, em SQL: a etiqueta, o filtro e o relatorio nunca discordam.
# A ordem importa: cada pedido tem no maximo uma situacao, a que mais pede atencao da loja.
refund_state = case(
    # Vale tambem para o estorno feito direto no Mercado Pago, que nao cria PaymentRefund
    (Order.payment_status == "refunded", "refunded"),
    (_has_refund("processing"), "refund_processing"),
    # Mesma condicao de cancel_order_by_store: so o pago online ("paid") tem dinheiro a estornar
    (and_(Order.status == "cancelled", Order.payment_status == "paid"), "refund_due"),
    (_has_refund("approved"), "partly_refunded"),
    else_=None,
)


# O que conta como venda e quanto dela voltou, em SQL: o relatorio e o painel inicial fazem a mesma conta
is_sale = or_(
    Order.payment_status.in_(["paid", "refunded"]),
    # Aqui cancelar desfaz a venda: nenhum dinheiro online entrou
    and_(Order.payment_status == "simulated_paid", Order.status != "cancelled"),
    # Retirada so conta quando o cliente levou (e pagou)
    and_(Order.payment_status == "pay_on_pickup", Order.status == "delivered"),
)
refunded_amount = case(
    # Estorno total pode ter vindo do Mercado Pago, sem PaymentRefund: vale o pedido inteiro
    (Order.payment_status == "refunded", Order.total_amount),
    else_=select(func.coalesce(func.sum(PaymentRefund.amount), 0))
    .where(PaymentRefund.order_id == Order.id, PaymentRefund.status == "approved")
    .correlate(Order)
    .scalar_subquery(),
)


def _refund_tag(state: str | None) -> dict[str, str | None]:
    return {"refund_state": state, "refund_label": REFUND_LABELS.get(state or "")}


def payment_method_label(db: Session, order: Order, simulated: set[int] | None = None) -> str:
    """Nome da forma de pagamento; a conta simulada nao leva o nome do Mercado Pago.

    Em listas grandes passe `simulated`, para nao consultar o banco a cada pedido.
    """
    if order.payment_method == "mercadopago_sandbox" and order.id in (
        simulated_order_ids(db, [order.id]) if simulated is None else simulated
    ):
        return "Pagamento simulado"
    return METHOD_LABELS.get(order.payment_method, order.payment_method)


_CUSTOMER_MESSAGE = {
    "ready_for_pickup": "ready",
    "shipped": "shipped",
    "delivered": "delivered",
    "cancelled": "cancelled",
}
_PAID_ONLY = {"confirmed", ARRIVED, "preparing", "ready_for_pickup", READY, "shipped", "delivered"}


def display_status(order: Order) -> str:
    """Status como as pessoas veem: 'pronto' e uma etapa da separacao."""
    if order.status == "preparing" and order.ready_for_pickup_at is not None:
        return "ready_for_pickup" if is_pickup_order(order) else READY
    if order.status == "confirmed" and has_on_request(order):
        return WAITING_SUPPLIER if order.supplier_arrived_at is None else ARRIVED
    return order.status


def _steps_until_ready(order: Order) -> list[str]:
    return [WAITING_SUPPLIER, ARRIVED, "preparing"] if has_on_request(order) else ["confirmed", "preparing"]


def order_steps(order: Order) -> list[dict[str, Any]]:
    """Etapas para a barra de acompanhamento do cliente."""
    current = display_status(order)
    if current == "cancelled":
        return []
    path = [
        *_steps_until_ready(order),
        *(["ready_for_pickup", "delivered"] if is_pickup_order(order) else ["shipped", "delivered"]),
    ]
    # Para quem espera em casa, "pronto" ainda e preparacao
    current = "preparing" if current == READY else current
    reached = path.index(current) if current in path else -1
    labels = {**STATUS_LABELS, "delivered": "Retirado" if is_pickup_order(order) else "Entregue"}
    return [
        {"label": labels[step], "done": index <= reached, "current": index == reached}
        for index, step in enumerate(path)
    ]


def next_statuses(order: Order) -> list[str]:
    """Botoes que fazem sentido agora, sem obrigar a passar por cada etapa."""
    current = display_status(order)
    if current in {"cancelled", "delivered"}:
        return []
    if order.payment_status in {"pending", "failed"}:
        return ["cancelled"]
    if current == WAITING_SUPPLIER:
        # Sem o produto na loja, nao ha o que separar
        return [ARRIVED, "cancelled"]
    path = [
        *_steps_until_ready(order),
        *(["ready_for_pickup", "delivered"] if is_pickup_order(order) else [READY, "shipped", "delivered"]),
    ]
    position = path.index(current) if current in path else -1
    return [*path[position + 1 :], "cancelled"]


def get_order(db: Session, order_number: str) -> Order:
    order = db.scalar(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.order_number == order_number.strip().lstrip("#").upper())
    )
    if order is None:
        raise ResourceNotFoundError("Pedido não encontrado. Confira o número.")
    return order


def serialize_admin_order(db: Session, order: Order, *, detail: bool = False) -> dict[str, Any]:
    name, phone = buyer_contact(db, order)
    status = display_status(order)
    payload: dict[str, Any] = {
        "order_number": order.order_number,
        "created_at": to_brasilia(order.created_at).strftime("%d/%m/%Y %H:%M"),
        "customer_name": name,
        "customer_phone": phone,
        "status": status,
        "status_label": STATUS_LABELS.get(status, status),
        "payment_status": order.payment_status,
        "payment_status_label": PAYMENT_STATUS_LABELS.get(order.payment_status, order.payment_status),
        "payment_method_label": payment_method_label(db, order),
        "is_pickup": is_pickup_order(order),
        "total_amount": float(order.total_amount),
        "items_count": sum(int(it.quantity) for it in order.items),
        "next_statuses": [{"value": s, "label": STATUS_LABELS[s]} for s in next_statuses(order)],
    }
    if detail:
        payload.update(
            {
                "subtotal": float(order.subtotal),
                "discount_amount": float(order.discount_amount or 0),
                "coupon_code": order.coupon_code,
                "shipping_fee": float(order.shipping_fee),
                "shipping_address": order.shipping_address,
                "recipient_name": order.recipient_name,
                "recipient_phone": order.recipient_phone,
                "notes": order.notes,
                "pickup_deadline": (
                    f"{order.pickup_deadline:%d/%m/%Y}" if order.pickup_deadline else None
                ),
                "items": [
                    {
                        "sku": it.product_sku,
                        "name": it.product_name,
                        "quantity": int(it.quantity),
                        "line_total": float(it.line_total),
                        "on_request": it.on_request,
                        "request_note": it.request_note,
                        "request_days": it.request_days,
                    }
                    for it in order.items
                ],
                "courier": describe_courier(db, order),
                "refund": refund_summary(db, order),
                **_refund_tag(db.scalar(select(refund_state).where(Order.id == order.id))),
                "history": status_history(db, order),
            }
        )
    return payload


_CHANNEL_NAMES = {"courier_link": "Entregador, pelo link", "pickup_deadline": "Prazo de retirada vencido"}


def status_history(db: Session, order: Order) -> list[dict[str, str]]:
    """Quem mudou a situacao, para qual e quando."""
    rows = db.scalars(
        select(AuditLog)
        .where(
            AuditLog.entity_type == "order",
            AuditLog.entity_id == order.order_number,
            AuditLog.action.in_(["order.status_updated", "order.courier_chosen", "order.courier_declined"]),
        )
        .order_by(AuditLog.id)
    )
    return [
        {
            "at": to_brasilia(row.created_at).strftime("%d/%m/%Y %H:%M"),
            "status_label": _history_label(row.action, row.after_json or {}),
            "by": row.actor_identifier or _CHANNEL_NAMES.get(row.actor_channel, "Sistema"),
        }
        for row in rows
    ]


def _history_label(action: str, after: dict[str, Any]) -> str:
    if action == "order.courier_chosen":
        return f"Entregador: {after.get('courier', '-')}"
    if action == "order.courier_declined":
        return f"{after.get('courier', '-')} não pode ir"
    return STATUS_LABELS.get(after.get("status", ""), "-")


def step_tells_customer(db: Session, step: str) -> bool:
    """Marcar esta etapa manda mensagem ao cliente? A tela so promete o aviso que vai sair."""
    return step in _CUSTOMER_MESSAGE and customer_is_told(db, _CUSTOMER_MESSAGE[step])


_HAS_ON_REQUEST = Order.items.any(OrderItem.on_request.is_(True))


def list_orders(
    db: Session, *, status: str | None = None, search: str | None = None, page: int = 1, size: int = 20
) -> dict[str, Any]:
    """Pedidos mais recentes. `status` aceita tambem 'open' (o que falta tratar) e as de REFUND_LABELS."""
    where: list[Any] = []
    if status == "open":
        where.append(Order.status.in_(["confirmed", "preparing", "shipped"]))
    elif status == "ready_for_pickup":
        where += [Order.status == "preparing", Order.ready_for_pickup_at.is_not(None)]
    elif status == "confirmed":
        where += [Order.status == "confirmed", ~_HAS_ON_REQUEST]
    elif status in {WAITING_SUPPLIER, ARRIVED}:
        came = Order.supplier_arrived_at.is_not(None)
        where += [Order.status == "confirmed", _HAS_ON_REQUEST, came if status == ARRIVED else ~came]
    elif status in STATUS_LABELS:
        where.append(Order.status == status)
    elif status in REFUND_LABELS:
        where.append(refund_state == status)
    term = (search or "").strip().lstrip("#")
    if term:
        like = f"%{term.replace('%', '').replace('_', '')}%"
        # Telefone fica cifrado no banco: so da para achar pelo numero completo
        phones = phone_search_values(term)
        where.append(
            or_(
                Order.order_number.ilike(like),
                Order.recipient_name.ilike(like),
                Order.recipient_phone.in_(phones),
                Order.customer_id.in_(
                    select(Customer.id).where(
                        or_(Customer.name.ilike(like), Customer.phone.in_(phones))
                    )
                ),
            )
        )
    rows = db.execute(
        select(Order, refund_state)
        .options(selectinload(Order.items))
        .where(*where)
        .order_by(Order.created_at.desc(), Order.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    total = db.scalar(select(func.count(Order.id)).where(*where)) or 0
    names = courier_names(db, [order for order, _state in rows])
    choosing = bool(active_couriers(db))
    return {
        "items": [
            {
                **serialize_admin_order(db, order),
                **_refund_tag(state),
                "courier_name": names.get(order.id),
                "needs_courier": (
                    choosing and order.id not in names and order.status != "confirmed" and needs_courier(order)
                ),
            }
            for order, state in rows
        ],
        "page": page,
        "total": total,
        "has_more": page * size < total,
    }


def _check_step(order: Order, target: str, previous: str, *, forward_only: bool) -> None:
    """O pedido pode ir para esta etapa?"""
    if forward_only and target not in next_statuses(order):
        raise DomainValidationError("A situação deste pedido já mudou.")
    if previous == "cancelled" and target != "cancelled":
        # O estoque ja voltou: reabrir venderia unidades que podem nao existir mais
        raise DomainValidationError("Pedido cancelado não pode ser reaberto. Faça um pedido novo.")
    if target in _PAID_ONLY and order.payment_status in {"pending", "failed"}:
        raise DomainValidationError("Este pedido ainda não foi pago.")
    if target == WAITING_SUPPLIER or (target == ARRIVED and not has_on_request(order)):
        raise DomainValidationError("Este pedido não tem encomenda para receber do fornecedor.")
    if previous == WAITING_SUPPLIER and target not in {ARRIVED, "cancelled"}:
        raise DomainValidationError('Marque primeiro "Chegou na loja", quando a encomenda chegar do fornecedor.')
    if target == "ready_for_pickup" and not is_pickup_order(order):
        raise DomainValidationError("Este pedido é para entrega, não para retirada.")
    if target == READY and is_pickup_order(order):
        raise DomainValidationError("Este pedido é para retirada, não para entrega.")


def _apply_step(db: Session, order: Order, target: str, previous: str) -> bool:
    """Grava a etapa no pedido. Devolve se ha dinheiro para devolver."""
    now = datetime.now(timezone.utc)
    if target == "cancelled":
        return cancel_order_by_store(db, order) if previous != "cancelled" else False
    if target == ARRIVED:
        order.supplier_arrived_at = order.supplier_arrived_at or now
        target = "confirmed"
    if target in {"ready_for_pickup", READY}:
        order.status = "preparing"
        order.ready_for_pickup_at = order.ready_for_pickup_at or now
        if order.payment_status == "pay_on_pickup":
            # O prazo conta do aviso de que esta pronto; nunca encurta o que ja foi prometido
            fresh = pickup_deadline_from_today(db)
            order.pickup_deadline = max(order.pickup_deadline or fresh, fresh)
        return False
    order.status = target
    if target != "delivered":
        order.ready_for_pickup_at = None
    order.delivered_at = (order.delivered_at or now) if target == "delivered" else None
    return False


def _close_unpaid_link(
    db: Session, settings: Settings, order: Order, *, transport: httpx.BaseTransport | None
) -> None:
    try:
        close_order_preference(db, settings, order=order, transport=transport)
    except (AlphatrixBaseError, httpx.HTTPError, ValueError) as exc:
        # Se o cliente pagar mesmo assim, a conciliacao avisa a equipe
        db.rollback()
        logger.warning("Link do pedido cancelado nao foi fechado (%s)", type(exc).__name__)


def change_order_status(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    target: str,
    actor: User | None,
    actor_channel: str,
    notify: bool,
    audit: dict[str, Any] | None = None,
    actor_identifier: str | None = None,
    forward_only: bool = False,
    courier_id: int | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    mp_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Muda a etapa do pedido, registra quem mudou e avisa o cliente nas etapas que importam.

    `forward_only`, dos links sem login, recusa a etapa que outra pessoa ja deixou para tras.
    `courier_id`: quem leva a entrega. Obrigatorio na preparacao quando ha mais de um entregador.
    """
    if target not in STATUS_LABELS:
        raise DomainValidationError("Status de pedido inválido.")
    db.refresh(order, with_for_update=True)
    previous = display_status(order)
    _check_step(order, target, previous, forward_only=forward_only)
    with_courier = target in STEPS_WITH_COURIER and not is_pickup_order(order)
    person = pick_courier(db, order, courier_id) if with_courier else None
    refund_required = _apply_step(db, order, target, previous)

    who = {"actor_user": actor, "actor_channel": actor_channel, "actor_identifier": actor_identifier, **(audit or {})}
    record_audit_log(
        db,
        action="order.status_updated",
        entity_type="order",
        entity_id=order.order_number,
        before_data={"status": previous},
        after_data={"status": target},
        **who,
    )
    to_courier = None
    if person is not None:
        to_courier = assign(db, settings, order, person, wuzapi_transport=wuzapi_transport, **who)
    elif target == READY and previous != target:
        to_courier = record_ready(db, settings, order, wuzapi_transport=wuzapi_transport)
    message = _CUSTOMER_MESSAGE.get(target) if notify and previous != target else None
    notices = [queue_order_step(db, order, message)] if message else []
    db.commit()

    if to_courier is not None:
        send_now(db, settings, [to_courier], wuzapi_transport=wuzapi_transport)
    if target == "cancelled" and previous != "cancelled":
        tell_order_is_over(db, settings, order, wuzapi_transport=wuzapi_transport)
    if order.status == "cancelled" and order.payment_status == "pending":
        _close_unpaid_link(db, settings, order, transport=mp_transport)

    notify_detail = "skipped"
    if message:
        result = deliver_notices(db, settings, notices, wuzapi_transport=wuzapi_transport).get(message)
        # Sem resultado, o processo de fundo tenta de novo
        result = result or {"status": "queued", "error": None}
        notify_detail = "sent" if result["status"] == "sent" else (result["error"] or result["status"])
    return {
        "order_number": order.order_number,
        "previous_status": previous,
        "status": display_status(order),
        "status_label": STATUS_LABELS[display_status(order)],
        "customer_notified": notify_detail == "sent",
        "notify_detail": notify_detail,
        "refund_required": refund_required,
        "courier_name": courier_names(db, [order]).get(order.id),
        "courier_notify": to_courier["deliveries"][0]["status"] if to_courier else None,
    }


def check_pickup(db: Session, order_number: str) -> dict[str, Any]:
    """Conferencia no balcao: pode entregar este pedido ou esta reserva?"""
    if order_number.strip().upper().startswith("RES-"):
        found = check_reservation_at_counter(db, order_number)
        if found["order_number"] is None:
            return found
        order_number = found["order_number"]
    order = get_order(db, order_number)
    status = display_status(order)
    if not is_pickup_order(order):
        verdict, message = "stop", "Este pedido é para entrega, não para retirada."
    elif status == "cancelled":
        verdict, message = "stop", "Pedido cancelado. Não entregar."
    elif status == "delivered":
        when = f" em {to_brasilia(order.delivered_at):%d/%m/%Y às %H:%M}" if order.delivered_at else ""
        verdict, message = "stop", f"Este pedido já foi retirado{when}."
    elif order.payment_status in {"pending", "failed"}:
        verdict, message = "stop", "O pagamento ainda não foi aprovado. Não entregar."
    elif order.payment_status == "refunded":
        verdict, message = "stop", "O valor deste pedido foi estornado. Não entregar."
    elif status == WAITING_SUPPLIER:
        verdict, message = "stop", "A encomenda ainda não chegou do fornecedor."
    elif order.payment_status == "pay_on_pickup":
        verdict, message = "charge", "Cobrar antes de entregar."
    else:
        verdict, message = "ok", "Pago. Confira o nome do cliente e entregue."
    return {
        "verdict": verdict,
        "message": message,
        "order": serialize_admin_order(db, order, detail=True),
    }


def waiting_pickups(db: Session) -> list[dict[str, Any]]:
    """Quem falta buscar no balcao: pedidos e reservas para retirada, o prazo mais curto primeiro."""
    orders = db.scalars(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.customer))
        .where(
            Order.status.in_(["confirmed", "preparing", "shipped"]),
            Order.payment_status.in_(["paid", "simulated_paid", "pay_on_pickup"]),
        )
        .order_by(Order.created_at)
    ).all()
    rows = [
        {
            "code": order.order_number,
            "kind": "Pedido",
            "customer_name": order.recipient_name or (order.customer.name if order.customer else None),
            "items": [f"{int(item.quantity)}x {item.product_name}" for item in order.items],
            "total_amount": float(order.total_amount),
            "to_charge": order.payment_status == "pay_on_pickup",
            "until": f"{order.pickup_deadline:%d/%m/%Y}" if order.pickup_deadline else None,
        }
        for order in orders
        if is_pickup_order(order) and display_status(order) != WAITING_SUPPLIER
    ]
    return waiting_reservations(db) + rows


def picking_list(db: Session) -> dict[str, Any]:
    """O que separar agora: por pedido e somado por produto."""
    orders = db.scalars(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.customer))
        .where(
            Order.status.in_(["confirmed", "preparing"]),
            Order.ready_for_pickup_at.is_(None),
            Order.payment_status.in_(["paid", "simulated_paid", "pay_on_pickup"]),
        )
        .order_by(Order.created_at)
    ).all()
    orders = [order for order in orders if display_status(order) != WAITING_SUPPLIER]
    totals: dict[str, dict[str, Any]] = {}
    for order in orders:
        for item in order.items:
            row = totals.setdefault(
                item.product_sku, {"sku": item.product_sku, "name": item.product_name, "quantity": 0}
            )
            row["quantity"] += int(item.quantity)
    return {
        "generated_at": now_brasilia().strftime("%d/%m/%Y %H:%M"),
        "products": sorted(totals.values(), key=lambda r: r["name"].lower()),
        "orders": [
            {
                "order_number": o.order_number,
                "customer_name": buyer_contact(db, o)[0],
                "is_pickup": is_pickup_order(o),
                "items": [
                    {"sku": it.product_sku, "name": it.product_name, "quantity": int(it.quantity)}
                    for it in o.items
                ],
            }
            for o in orders
        ],
    }


def sales_report(db: Session, *, start: date, end: date) -> dict[str, Any]:
    """Vendas do periodo por dia, produto e forma de pagamento, no dia de Brasilia.

    Vendido (`revenue`) e tudo que foi pago, mesmo o que depois foi estornado ou cancelado: o estorno
    sai uma vez so, em `refunded`. `net_revenue` = vendido - estornado.
    """
    if end < start:
        raise DomainValidationError("A data final deve ser igual ou depois da inicial.")
    if (end - start).days > 366:
        raise DomainValidationError("Escolha um período de até um ano.")
    zone = now_brasilia().tzinfo
    begin_at = datetime.combine(start, time.min, tzinfo=zone).astimezone(timezone.utc)
    end_at = datetime.combine(end + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc)
    in_period = (Order.created_at >= begin_at, Order.created_at < end_at)
    # Uma consulta para o periodo todo: por pedido, o relatorio de um mes cheio travava a tela
    sold = db.execute(
        select(Order, refunded_amount, refund_state)
        .options(selectinload(Order.items))
        .where(*in_period, is_sale)
    ).all()
    to_receive = Decimal(
        db.scalar(
            select(func.coalesce(func.sum(Order.total_amount), 0)).where(
                *in_period, Order.payment_status == "pay_on_pickup", Order.status.not_in(["delivered", "cancelled"])
            )
        )
        or 0
    )
    simulated = simulated_order_ids(
        db, [o.id for o, *_ in sold if o.payment_method == "mercadopago_sandbox"]
    )
    by_day: dict[str, dict[str, Any]] = {}
    by_product: dict[str, dict[str, Any]] = {}
    by_method: dict[str, dict[str, Any]] = {}
    revenue = Decimal("0")
    returned = Decimal("0")
    refund_due = Decimal("0")

    def add(bucket: dict[str, dict[str, Any]], key: str, label: str, qty: int, value: Decimal) -> None:
        row = bucket.setdefault(key, {"label": label, "quantity": 0, "total": Decimal("0")})
        row["quantity"] += qty
        row["total"] += value

    for order, refunded_value, state in sold:
        value = Decimal(order.total_amount)
        revenue += value
        back = Decimal(refunded_value or 0)
        returned += back
        if state == "refund_due":
            refund_due += value - back
        day = to_brasilia(order.created_at).date()
        add(by_day, day.isoformat(), day.strftime("%d/%m/%Y"), 1, value)
        method = payment_method_label(db, order, simulated)
        add(by_method, method, method, 1, value)
        for item in order.items:
            add(by_product, item.product_sku, item.product_name, int(item.quantity), Decimal(item.line_total))

    def rows(bucket: dict[str, dict[str, Any]], *, by_key: bool = False) -> list[dict[str, Any]]:
        ordered = (
            [bucket[k] for k in sorted(bucket)]
            if by_key
            else sorted(bucket.values(), key=lambda r: r["total"], reverse=True)
        )
        return [{**r, "total": float(r["total"])} for r in ordered]

    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "orders": len(sold),
        "revenue": float(revenue),
        "refunded": float(returned),
        "net_revenue": float(revenue - returned),
        "refund_due": float(refund_due),
        "average_ticket": float((revenue / len(sold)).quantize(Decimal("0.01"))) if sold else 0.0,
        "to_receive_on_pickup": float(to_receive),
        "by_day": rows(by_day, by_key=True),
        "by_product": rows(by_product),
        "by_payment_method": rows(by_method),
    }


def sold_quantities(db: Session, *, days: int) -> dict[int, int]:
    """Unidades vendidas por produto nos ultimos dias (base da sugestao de reposicao)."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.execute(
        select(OrderItem.product_id, OrderItem.quantity)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.created_at >= since,
            Order.status != "cancelled",
            Order.payment_status.in_(["paid", "simulated_paid", "pay_on_pickup"]),
        )
    ).all()
    totals: dict[int, int] = {}
    for product_id, quantity in rows:
        if product_id is not None:
            totals[product_id] = totals.get(product_id, 0) + int(quantity)
    return totals
