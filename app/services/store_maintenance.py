"""Tarefas automaticas da loja: lembretes, estoque baixo, recompra, uso da IA e backup diario."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
from typing import Any

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.event_log import prune_event_log
from app.database.models import (
    Cart,
    CartItem,
    Customer,
    Inventory,
    Order,
    OrderItem,
    PaymentTransaction,
    Product,
)
from app.services.ai_usage_service import flush_usage, warn_if_near_limit
from app.services import ai_quality_service as quality
from app.services.backup_service import run_daily_backup
from app.services.campaign_coupon_service import clear_ended_coupons
from app.services.cart_service import PIX_WAITING_DETAIL
from app.services.ai_models_service import apply_stored
from app.services.offsite_backup_service import send_newest_in_background, warn_owner_if_late
from app.services.operations.pickups import remind_pickups, tell_expired_pickups
from app.services.order_admin_service import change_order_status
from app.services.opening_summary import send_opening_summaries
from app.services.order_messages import notify_order_customer
from app.services.notice_pace import is_paced, line_summary
from app.services.order_notice_queue import send_overdue_notices
from app.services.owner_alerts import notify_owner
from app.services.public_address_service import public_base_url
from app.services.panel_settings_service import get_panel_setting
from app.services.staff_notifications import CART_LINE, clean_line, dispatch_staff_notification, notify_customer
from app.services.task_claims import claim_task
from app.services.whatsapp_cloud_service import build_whatsapp_sender, can_start_conversation
from app.timezone_utils import now_brasilia

logger = logging.getLogger(__name__)

REMINDERS_KEY = "reminders"
REMINDER_DEFAULTS: dict[str, Any] = {
    "payment_reminder": True,
    "abandoned_cart": False,
    "abandoned_cart_hours": 24,
    "repurchase": False,
    "low_stock_alert": True,
    # {id do produto: dias ate acabar}
    "repurchase_days": {},
}
_OPT_OUT_LINE = "Para não receber lembretes, responda SAIR."
_CART_REMINDER_GAP = timedelta(days=30)
_CART_MAX_AGE = timedelta(days=7)
_BATCH = 50


def is_friendly_hour() -> bool:
    return 9 <= now_brasilia().hour < 20


def send_payment_reminders(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> int:
    """Lembra, uma vez, quem gerou o Pix e ainda nao pagou, antes de o pedido vencer."""
    now = datetime.now(timezone.utc)
    ttl = timedelta(minutes=settings.mercadopago_order_ttl_minutes)
    rows = db.execute(
        select(Order.id, PaymentTransaction.checkout_url)
        .join(PaymentTransaction, PaymentTransaction.order_id == Order.id)
        .where(
            Order.status == "pending",
            Order.payment_status == "pending",
            Order.payment_reminder_at.is_(None),
            PaymentTransaction.status == "pending",
            PaymentTransaction.status_detail == PIX_WAITING_DETAIL,
            Order.created_at <= now - ttl / 2,
            Order.created_at > now - ttl,
        )
        .limit(_BATCH)
    ).all()
    sent = 0
    for order_id, checkout_url in rows:
        claimed = db.execute(
            update(Order)
            .where(
                Order.id == order_id,
                Order.payment_reminder_at.is_(None),
                Order.payment_status == "pending",
            )
            .values(payment_reminder_at=now)
        )
        db.commit()
        if claimed.rowcount != 1:
            continue
        order = db.get(Order, order_id)
        assert order is not None
        notify_order_customer(
            db,
            settings,
            order=order,
            kind="pay_reminder",
            link=checkout_url,
            wuzapi_transport=wuzapi_transport,
        )
        sent += 1
    return sent


def cancel_unclaimed_pickups(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> list[str]:
    """Devolve ao estoque o pedido que ninguem foi buscar nem pagar ate o fim do prazo."""
    overdue = (
        Order.payment_status == "pay_on_pickup",
        Order.status.in_(["confirmed", "preparing"]),
        Order.pickup_deadline < now_brasilia().date(),
    )
    cancelled = []
    for order_id in db.scalars(select(Order.id).where(*overdue).order_by(Order.id).limit(_BATCH)).all():
        # Confere de novo com a linha travada: o balcao pode ter acabado de entregar
        order = db.scalar(
            select(Order)
            .where(Order.id == order_id, *overdue)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if order is None:
            db.rollback()
            continue
        change_order_status(
            db,
            settings,
            order=order,
            target="cancelled",
            actor=None,
            actor_channel="pickup_deadline",
            notify=True,
            wuzapi_transport=wuzapi_transport,
        )
        cancelled.append(order.order_number)
    return cancelled


def send_abandoned_cart_reminders(
    db: Session,
    settings: Settings,
    *,
    hours: int,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> int:
    """Um lembrete por mes, so para quem marcou que aceita e nao comprou depois."""
    now = datetime.now(timezone.utc)
    last_change = (
        select(CartItem.cart_id, func.max(CartItem.updated_at).label("changed_at"))
        .group_by(CartItem.cart_id)
        .subquery()
    )
    rows = db.execute(
        select(Cart, Customer, last_change.c.changed_at)
        .join(last_change, last_change.c.cart_id == Cart.id)
        .join(Customer, Customer.user_id == Cart.user_id)
        .where(
            Cart.status == "active",
            Customer.marketing_opt_in_at.is_not(None),
            Customer.phone.is_not(None),
            last_change.c.changed_at <= now - timedelta(hours=hours),
            last_change.c.changed_at > now - _CART_MAX_AGE,
            or_(Cart.reminded_at.is_(None), Cart.reminded_at < now - _CART_REMINDER_GAP),
            ~select(Order.id)
            .where(Order.user_id == Cart.user_id, Order.created_at >= last_change.c.changed_at)
            .exists(),
        )
        .limit(_BATCH)
    ).all()
    sent = 0
    for cart, customer, _changed in rows:
        claimed = db.execute(
            update(Cart)
            .where(Cart.id == cart.id, or_(Cart.reminded_at.is_(None), Cart.reminded_at < now - _CART_REMINDER_GAP))
            .values(reminded_at=now)
        )
        db.commit()
        if claimed.rowcount != 1:
            continue
        names = [clean_line(item.product.name, "Produto") for item in cart.items[:3]]
        lines = [
            f"Olá, {clean_line(customer.name, '').split(' ')[0]}. Seus produtos continuam no carrinho:",
            "",
            *names,
            "",
        ]
        lines.append(_OPT_OUT_LINE)
        # O link fica por ultimo: e o que vira botao
        if base_url := public_base_url(db, settings):
            lines += ["", f"{CART_LINE}{base_url}/carrinho"]
        notify_customer(
            db,
            settings,
            phone=customer.phone or "",
            name=customer.name,
            event_type="abandoned_cart",
            marketing=True,
            reference_code=f"CART-{cart.id}",
            message="\n".join(lines),
            wuzapi_transport=wuzapi_transport,
        )
        sent += 1
    return sent


def send_repurchase_reminders(
    db: Session,
    settings: Settings,
    *,
    days_by_product: dict[str, Any],
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> int:
    """Avisa quando um produto de uso continuo deve estar acabando, se o cliente aceitou e nao recomprou."""
    now = datetime.now(timezone.utc)
    sent = 0
    for raw_id, raw_days in days_by_product.items():
        product_id, days = int(raw_id), int(raw_days)
        bought_later = (
            select(Order.id)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .where(
                Order.user_id == Customer.user_id,
                OrderItem.product_id == product_id,
                Order.status != "cancelled",
                Order.created_at > now - timedelta(days=days),
            )
            .exists()
        )
        rows = db.execute(
            select(Order.order_number, Customer, Product.name)
            .join(OrderItem, OrderItem.order_id == Order.id)
            .join(Product, Product.id == OrderItem.product_id)
            .join(Customer, Customer.id == Order.customer_id)
            .where(
                OrderItem.product_id == product_id,
                Product.is_active.is_(True),
                Order.status == "delivered",
                Order.delivered_at <= now - timedelta(days=days),
                # Ligar a funcao hoje nao dispara lembrete de compra antiga
                Order.delivered_at > now - timedelta(days=days + 7),
                Customer.marketing_opt_in_at.is_not(None),
                Customer.phone.is_not(None),
                ~bought_later,
            )
            .limit(_BATCH)
        ).all()
        for number, customer, product_name in rows:
            if not claim_task(db, f"repurchase:{number}:{product_id}"):
                continue
            notify_customer(
                db,
                settings,
                phone=customer.phone or "",
                name=customer.name,
                event_type="repurchase",
                marketing=True,
                reference_code=number,
                message=(
                    f"Olá, {clean_line(customer.name, '').split(' ')[0]}. "
                    f"Seu {clean_line(product_name, 'produto')} deve estar acabando.\n\n"
                    f"Se quiser repor, responda esta mensagem.\n{_OPT_OUT_LINE}"
                ),
                wuzapi_transport=wuzapi_transport,
            )
            sent += 1
    return sent


def send_low_stock_alert(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> int:
    """Um aviso por produto por semana, juntos na mesma mensagem."""
    week = now_brasilia().strftime("%G-W%V")
    rows = db.execute(
        select(Product.id, Product.name, Product.sku, Inventory.quantity_available, Inventory.quantity_reserved)
        .join(Inventory, Inventory.product_id == Product.id)
        .where(
            Product.is_active.is_(True),
            # A loja repoe este produto quando o cliente encomenda
            Product.on_request.is_(False),
            Inventory.quantity_available - Inventory.quantity_reserved <= Inventory.min_stock_level,
        )
        .order_by(Product.name)
        .limit(_BATCH)
    ).all()
    fresh = [row for row in rows if claim_task(db, f"low_stock:{week}:{row.id}")]
    if not fresh:
        return 0
    lines = [
        f"{clean_line(r.name, 'Produto')} ({r.sku}): {r.quantity_available - r.quantity_reserved} un."
        for r in fresh
    ]
    dispatch_staff_notification(
        department="compras",
        event_type="low_stock",
        message="\n".join(["ESTOQUE BAIXO", "", *lines, "", "Veja a sugestão de reposição no painel."]),
        reference_code=f"STOCK-{week}",
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
        commit=True,
    )
    return len(fresh)


def run_store_maintenance(
    db: Session,
    settings: Settings,
    *,
    rag_service: Any = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> None:
    """O que a loja faz sozinha, a cada volta do processo de fundo: copia do banco, avisos e lembretes.

    Mensagem ao cliente so sai em horario decente e com o WhatsApp ligado. Uma tarefa que falha
    nao impede as outras.
    """

    def _key() -> None:
        if apply_stored(db, settings) and rag_service is not None:
            rag_service.vector_store_manager.reset_embeddings()

    def _usage() -> None:
        if flush_usage(db):
            warn_if_near_limit(db, settings, wuzapi_transport=wuzapi_transport)

    def _ai_problems() -> None:
        quality.flush_turns(db)
        # Um aviso por problema a cada 6 horas, mesmo com dois processos rodando
        now = now_brasilia()
        for problem in quality.find_problems(db):
            if claim_task(db, f"ai_alert:{problem.kind}:{now:%Y-%m-%d}:{now.hour // 6}"):
                notify_owner(
                    db, settings, subject=problem.subject, body=problem.body, wuzapi_transport=wuzapi_transport
                )

    def _cleanup() -> None:
        if claim_task(db, f"ai_cleanup:{now_brasilia():%Y-%m-%d}"):
            quality.delete_old(db)
            prune_event_log(settings)

    tasks: list[Callable[[], Any]] = [
        _key, _usage, _ai_problems, _cleanup, lambda: run_daily_backup(db, settings), lambda: clear_ended_coupons(db),
        lambda: send_overdue_notices(db, settings, wuzapi_transport=wuzapi_transport),
        lambda: send_opening_summaries(db, settings, wuzapi_transport=wuzapi_transport),
        lambda: send_newest_in_background(db, settings),
        lambda: warn_owner_if_late(db, settings, wuzapi_transport=wuzapi_transport),
    ]
    if is_friendly_hour():
        # O cliente recebe o aviso, entao nao pode ser de madrugada
        tasks.append(
            lambda: cancel_unclaimed_pickups(db, settings, wuzapi_transport=wuzapi_transport)
        )
    # Sem WhatsApp ligado nada e marcado como avisado: o lembrete sai quando ele voltar
    if can_start_conversation(*build_whatsapp_sender(db, settings, transport=wuzapi_transport)):
        if is_friendly_hour():
            tasks += [
                lambda: remind_pickups(db, settings, wuzapi_transport=wuzapi_transport),
                lambda: tell_expired_pickups(db, settings, wuzapi_transport=wuzapi_transport),
            ]
        options = get_panel_setting(db, REMINDERS_KEY, REMINDER_DEFAULTS)
        if options["payment_reminder"]:
            tasks.append(
                lambda: send_payment_reminders(db, settings, wuzapi_transport=wuzapi_transport)
            )
        if is_friendly_hour():
            if options["low_stock_alert"]:
                tasks.append(
                    lambda: send_low_stock_alert(db, settings, wuzapi_transport=wuzapi_transport)
                )
            marketing_ok = can_start_conversation(
                *build_whatsapp_sender(
                    db, settings, transport=wuzapi_transport, allow_cloud=False
                )
            )
            # Com avisos esperando a vez, a propaganda aguarda: na fila ela sairia velha
            marketing_ok = marketing_ok and not (is_paced(settings) and line_summary(db, settings)["waiting"])
            if options["abandoned_cart"] and marketing_ok:
                tasks.append(
                    lambda: send_abandoned_cart_reminders(
                        db,
                        settings,
                        hours=int(options["abandoned_cart_hours"]),
                        wuzapi_transport=wuzapi_transport,
                    )
                )
            if options["repurchase"] and marketing_ok:
                tasks.append(
                    lambda: send_repurchase_reminders(
                        db,
                        settings,
                        days_by_product=options["repurchase_days"],
                        wuzapi_transport=wuzapi_transport,
                    )
                )
    for task in tasks:
        try:
            task()
        except Exception as exc:
            db.rollback()
            logger.warning("Tarefa automatica falhou (%s)", type(exc).__name__)
