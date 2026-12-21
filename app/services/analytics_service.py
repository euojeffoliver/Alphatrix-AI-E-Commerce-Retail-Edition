"""Metricas gerenciais reais do painel administrativo calculadas a partir do banco de dados."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import time
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.database.models import (
    Category,
    Conversation,
    Customer,
    Inventory,
    Order,
    OrderItem,
    Product,
    Reservation,
)

_PERIOD_META: dict[str, tuple[str, int]] = {
    "today": ("Hoje", 1),
    "7d": ("Últimos 7 dias", 7),
    "30d": ("Últimos 30 dias", 30),
    "90d": ("Últimos 90 dias", 90),
}

_STATUS_MAP: dict[str, tuple[str, str]] = {
    "confirmed": ("approved", "Confirmado"),
    "paid": ("approved", "Pago"),
    "delivered": ("approved", "Retirado / Entregue"),
    "completed": ("approved", "Concluído"),
    "ready_for_pickup": ("approved", "Pronto para Retirada"),
    "pending": ("pending", "Pendente"),
    "processing": ("pending", "Em Separação"),
    "cancelled": ("cancelled", "Cancelado"),
}


def _ensure_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _initials(name: str) -> str:
    parts = [p for p in (name or "CL").strip().split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    return (parts[0][:2] if parts else "CL").upper()


def _format_time_ago(created_at: datetime, now: datetime) -> str:
    diff_sec = max(0, int((now - _ensure_utc(created_at)).total_seconds()))
    if diff_sec < 60:
        return "agora"
    if diff_sec < 3600:
        return f"há {diff_sec // 60} min"
    if diff_sec < 86400:
        return f"há {diff_sec // 3600}h"
    return f"há {diff_sec // 86400}d"


def _build_buckets(
    period: str, now: datetime
) -> list[tuple[str, datetime, datetime]]:
    """Constroi janelas cronologicas reais para o grafico e sparklines."""
    if period == "today":
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return [
            (f"{h:02d}h", day_start + timedelta(hours=h), day_start + timedelta(hours=h + 4))
            for h in range(0, 24, 4)
        ]

    total_days = _PERIOD_META[period][1]
    end_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_day = end_day - timedelta(days=total_days)

    if period == "7d":
        return [
            (
                (start_day + timedelta(days=i)).strftime("%d/%m"),
                start_day + timedelta(days=i),
                start_day + timedelta(days=i + 1),
            )
            for i in range(7)
        ]

    step_days = 5 if period == "30d" else 15
    buckets: list[tuple[str, datetime, datetime]] = []
    cursor = start_day
    while cursor < end_day:
        nxt = min(end_day, cursor + timedelta(days=step_days))
        buckets.append((cursor.strftime("%d/%m"), cursor, nxt))
        cursor = nxt
    return buckets


_ANALYTICS_CACHE_TTL_SECONDS = 20.0
_ANALYTICS_CACHE_LOCK = threading.RLock()
_ANALYTICS_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}


def invalidate_analytics_cache() -> None:
    """Limpa o cache em memoria de metricas gerenciais."""
    with _ANALYTICS_CACHE_LOCK:
        _ANALYTICS_CACHE.clear()


def build_admin_analytics(
    db: Session,
    *,
    period: str = "7d",
    channel: str = "all",
    indexed_vectors: int = 0,
) -> dict[str, Any]:
    """Calcula metricas gerenciais 100% reais usando agregacoes e janelas SQL."""
    norm_period = period if period in _PERIOD_META else "7d"
    norm_channel = channel if channel in {"all", "whatsapp", "store"} else "all"
    period_label, period_days = _PERIOD_META[norm_period]

    now = datetime.now(timezone.utc)
    if norm_period == "today":
        window_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        prev_start = window_start - timedelta(days=1)
    else:
        end_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        window_start = end_day - timedelta(days=period_days)
        prev_start = window_start - timedelta(days=period_days)

    ord_stats = db.execute(
        select(func.count(Order.id), func.max(Order.id), func.max(Order.updated_at))
    ).one()
    resv_stats = db.execute(
        select(func.count(Reservation.id), func.max(Reservation.id), func.max(Reservation.updated_at))
    ).one()
    real_order_count = int(ord_stats[0] or 0)
    real_reservations_count = int(resv_stats[0] or 0)
    real_conversations = int(db.scalar(select(func.count(Conversation.id))) or 0)
    wa_conversations = int(
        db.scalar(
            select(func.count(Conversation.id)).where(
                Conversation.channel.ilike("%whatsapp%")
            )
        )
        or 0
    )
    active_products_count = int(
        db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0
    )
    total_customers_db = int(db.scalar(select(func.count(Customer.id))) or 0)

    bind = db.get_bind()
    bind_key = f"{id(bind)}:{bind.url}" if bind is not None else "session"
    freshness_key = (
        bind_key,
        norm_period,
        norm_channel,
        real_order_count,
        ord_stats[1],
        str(ord_stats[2] or ""),
        real_reservations_count,
        resv_stats[1],
        str(resv_stats[2] or ""),
        real_conversations,
        wa_conversations,
        active_products_count,
        total_customers_db,
        indexed_vectors,
    )
    mono_now = time.monotonic()
    with _ANALYTICS_CACHE_LOCK:
        cached = _ANALYTICS_CACHE.get(freshness_key)
        if cached is not None and cached[0] > mono_now:
            return copy.deepcopy(cached[1])

    period_order_rows = db.execute(
        select(Order.created_at, Order.total_amount, Order.status, Order.user_id).where(
            Order.created_at >= window_start,
            Order.status != "cancelled",
        )
    ).all()
    prev_rev_raw = (
        db.scalar(
            select(func.coalesce(func.sum(Order.total_amount), 0)).where(
                Order.created_at >= prev_start,
                Order.created_at < window_start,
                Order.status != "cancelled",
            )
        )
        or 0
    )
    period_res_rows = db.execute(
        select(
            Reservation.created_at,
            Reservation.status,
            Reservation.customer_id,
            Reservation.session_id,
        ).where(
            Reservation.created_at >= window_start,
            Reservation.status != "cancelled",
        )
    ).all()

    store_revenue_all = round(
        sum(float(Decimal(row[1])) for row in period_order_rows), 2
    )
    store_orders_count = len(period_order_rows)
    wa_orders_count = len(period_res_rows)
    wa_revenue_est = 0.0

    filtered_orders = period_order_rows if norm_channel in {"all", "store"} else []
    filtered_reservations = period_res_rows if norm_channel in {"all", "whatsapp"} else []

    total_revenue = round(
        sum(float(Decimal(row[1])) for row in filtered_orders), 2
    )
    total_orders = len(filtered_orders) + len(filtered_reservations)
    avg_ticket = round(total_revenue / len(filtered_orders), 2) if filtered_orders else 0.0

    store_buyers = {row[3] for row in period_order_rows}
    wa_customers = wa_conversations + len(
        {row[2] or row[3] for row in period_res_rows if (row[2] or row[3])}
    )
    store_customers = max(len(store_buyers), total_customers_db)
    if norm_channel == "whatsapp":
        total_customers = wa_customers
    elif norm_channel == "store":
        total_customers = store_customers
    else:
        total_customers = wa_customers + store_customers

    prev_rev = (
        round(float(Decimal(prev_rev_raw)), 2) if norm_channel in {"all", "store"} else 0.0
    )
    if prev_rev > 0 and total_revenue >= 0:
        pct_diff = ((total_revenue - prev_rev) / prev_rev) * 100.0
        sign = "+" if pct_diff >= 0 else ""
        revenue_delta = f"{sign}{pct_diff:.1f}% vs. período anterior".replace(".", ",")
    elif total_revenue > 0:
        revenue_delta = "Receita registrada no período"
    else:
        revenue_delta = "Sem vendas no período"

    orders_delta = (
        f"{len(filtered_orders)} pedido(s) · {len(filtered_reservations)} reserva(s)"
        if total_orders > 0
        else "Nenhum pedido registrado"
    )
    customers_delta = f"{wa_customers} WhatsApp · {store_customers} Loja"

    conversion_base = max(total_customers, real_conversations)
    conversion_rate = (
        round(min(100.0, (total_orders / conversion_base) * 100.0), 1)
        if conversion_base > 0 and total_orders > 0
        else 0.0
    )
    completed_count = sum(
        1 for row in filtered_orders if row[2] in {"confirmed", "paid", "delivered", "completed", "ready_for_pickup"}
    ) + sum(1 for row in filtered_reservations if row[1] in {"active", "confirmed", "completed"})
    satisfaction_rate = (
        round((completed_count / total_orders) * 100.0, 1) if total_orders > 0 else 0.0
    )

    # Serie temporal real distribuida pelas janelas do periodo
    buckets = _build_buckets(norm_period, now)
    series: list[dict[str, Any]] = []
    for label, b_start, b_end in buckets:
        b_orders = [
            row for row in filtered_orders if b_start <= _ensure_utc(row[0]) < b_end
        ]
        b_res = [
            row for row in filtered_reservations if b_start <= _ensure_utc(row[0]) < b_end
        ]
        b_rev = round(sum(float(Decimal(row[1])) for row in b_orders), 2)
        b_cnt = len(b_orders) + len(b_res)
        series.append(
            {
                "label": label,
                "revenue": b_rev,
                "orders": b_cnt,
                "avg_ticket": round(b_rev / len(b_orders), 2) if b_orders else 0.0,
            }
        )

    # Distribuicao por canal
    total_channel_ops = store_orders_count + wa_orders_count
    if store_revenue_all > 0:
        wa_share = int(round((wa_revenue_est / store_revenue_all) * 100)) if wa_revenue_est else 0
        store_share = 100 - wa_share
    elif total_channel_ops > 0:
        wa_share = int(round((wa_orders_count / total_channel_ops) * 100))
        store_share = 100 - wa_share
    else:
        wa_share = 0
        store_share = 0

    channels_breakdown = [
        {
            "id": "whatsapp",
            "label": "Atendimento WhatsApp",
            "share": wa_share,
            "revenue": wa_revenue_est,
            "orders": wa_orders_count,
            "color": "#16a34a",
        },
        {
            "id": "store",
            "label": "Loja Online",
            "share": store_share,
            "revenue": store_revenue_all,
            "orders": store_orders_count,
            "color": "#0b3d91",
        },
    ]

    # Ranking real de produtos e categorias agregados direto no SQL (GROUP BY + LIMIT 5)
    top_products: list[dict[str, Any]] = []
    categories_breakdown: list[dict[str, Any]] = []
    if filtered_orders:
        top_rows = db.execute(
            select(
                OrderItem.product_id,
                func.max(OrderItem.product_sku).label("sku"),
                func.max(OrderItem.product_name).label("name"),
                func.coalesce(func.max(Category.name), "Geral").label("category"),
                func.max(Product.image_url).label("image_url"),
                func.max(OrderItem.unit_price).label("unit_price"),
                func.coalesce(func.max(Inventory.quantity_available), 0).label("stock"),
                func.sum(OrderItem.quantity).label("units_sold"),
                func.sum(OrderItem.line_total).label("revenue"),
            )
            .select_from(OrderItem)
            .join(Order, OrderItem.order_id == Order.id)
            .outerjoin(Product, OrderItem.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .outerjoin(Inventory, Inventory.product_id == Product.id)
            .where(Order.created_at >= window_start, Order.status != "cancelled")
            .group_by(OrderItem.product_id)
            .order_by(func.sum(OrderItem.quantity).desc(), func.sum(OrderItem.line_total).desc())
            .limit(5)
        ).all()

        max_units = max((int(r.units_sold or 0) for r in top_rows), default=1)
        for r in top_rows:
            units_sold = int(r.units_sold or 0)
            top_products.append(
                {
                    "sku": r.sku,
                    "name": r.name,
                    "category": r.category or "Geral",
                    "image_url": r.image_url or "/static/images/favicon.svg",
                    "price": float(Decimal(r.unit_price or 0)),
                    "stock": int(r.stock or 0),
                    "units_sold": units_sold,
                    "revenue": round(float(Decimal(r.revenue or 0)), 2),
                    "bar_pct": max(14, int(round((units_sold / max(1, max_units)) * 100))),
                }
            )

        cat_rows = db.execute(
            select(
                func.coalesce(Category.name, "Geral").label("cat_name"),
                func.coalesce(func.sum(OrderItem.line_total), 0).label("rev"),
            )
            .select_from(OrderItem)
            .join(Order, OrderItem.order_id == Order.id)
            .outerjoin(Product, OrderItem.product_id == Product.id)
            .outerjoin(Category, Product.category_id == Category.id)
            .where(Order.created_at >= window_start, Order.status != "cancelled")
            .group_by(func.coalesce(Category.name, "Geral"))
            .order_by(func.sum(OrderItem.line_total).desc())
        ).all()
        cat_totals = [(str(r.cat_name or "Geral"), float(Decimal(r.rev or 0))) for r in cat_rows]
        grand_cat = sum(val for _, val in cat_totals)
        palette = ["#0b3d91", "#f59e0b", "#16a34a", "#2563eb", "#7c3aed"]
        if grand_cat > 0:
            categories_breakdown = [
                {
                    "name": cat_name,
                    "revenue": round(val, 2),
                    "share": max(1, int(round((val / grand_cat) * 100))),
                    "color": palette[idx % len(palette)],
                }
                for idx, (cat_name, val) in enumerate(cat_totals)
            ]

    # Feed real de pedidos e reservas recentes limitado no SQL (LIMIT 12)
    feed_entries: list[tuple[datetime, dict[str, Any]]] = []
    if norm_channel in {"all", "store"}:
        recent_orders_rows = (
            db.scalars(
                select(Order)
                .options(
                    joinedload(Order.items),
                    joinedload(Order.user),
                    joinedload(Order.customer),
                )
                .order_by(Order.created_at.desc(), Order.id.desc())
                .limit(12)
            )
            .unique()
            .all()
        )
        for order in recent_orders_rows:
            customer_name = (
                order.user.full_name
                if order.user
                else (order.customer.name if order.customer else "Cliente ALPHATRIX")
            )
            summary = (
                ", ".join(f"{it.quantity}x {it.product_name}" for it in order.items[:2])
                or "Pedido na loja"
            )
            st_key, st_label = _STATUS_MAP.get(order.status, ("pending", order.status.title()))
            feed_entries.append(
                (
                    _ensure_utc(order.created_at),
                    {
                        "order_code": f"#{order.order_number}",
                        "customer_name": customer_name,
                        "initials": _initials(customer_name),
                        "channel": "store",
                        "channel_label": "Loja Online",
                        "items_summary": summary,
                        "amount": float(Decimal(order.total_amount)),
                        "status_key": st_key,
                        "status_label": st_label,
                        "time_ago": _format_time_ago(order.created_at, now),
                        "is_real": True,
                    },
                )
            )

    if norm_channel in {"all", "whatsapp"}:
        recent_resv_rows = (
            db.scalars(
                select(Reservation)
                .options(
                    joinedload(Reservation.product),
                    joinedload(Reservation.customer),
                    joinedload(Reservation.user),
                )
                .order_by(Reservation.created_at.desc(), Reservation.id.desc())
                .limit(12)
            )
            .unique()
            .all()
        )
        for res in recent_resv_rows:
            customer_name = (
                res.customer.name
                if res.customer
                else (res.user.full_name if res.user else "Cliente WhatsApp")
            )
            prod_name = res.product.name if res.product else "Produto reservado"
            unit_price = Decimal(res.product.price) if res.product else Decimal("0.00")
            est_amount = float(unit_price * res.quantity)
            st_key = "cancelled" if res.status == "cancelled" else "pending"
            st_label = "Reserva Cancelada" if res.status == "cancelled" else "Reserva Balcão"
            feed_entries.append(
                (
                    _ensure_utc(res.created_at),
                    {
                        "order_code": f"#{res.reservation_code}",
                        "customer_name": customer_name,
                        "initials": _initials(customer_name),
                        "channel": "whatsapp",
                        "channel_label": "Atendimento WhatsApp",
                        "items_summary": f"{res.quantity}x {prod_name} (Retirada na loja)",
                        "amount": est_amount,
                        "status_key": st_key,
                        "status_label": st_label,
                        "time_ago": _format_time_ago(res.created_at, now),
                        "is_real": True,
                    },
                )
            )

    feed_entries.sort(key=lambda pair: pair[0], reverse=True)
    recent_orders = [entry for _, entry in feed_entries[:8]]

    result = {
        "period": norm_period,
        "period_label": period_label,
        "channel": norm_channel,
        "kpis": {
            "revenue": total_revenue,
            "revenue_delta": revenue_delta,
            "orders": total_orders,
            "orders_delta": orders_delta,
            "avg_ticket": avg_ticket,
            "customers": total_customers,
            "customers_delta": customers_delta,
            "conversion_rate": conversion_rate,
            "satisfaction_rate": satisfaction_rate,
        },
        "sparklines": {
            "revenue": [pt["revenue"] for pt in series],
            "orders": [pt["orders"] for pt in series],
            "customers": [total_customers for _ in series],
            "conversion": [conversion_rate for _ in series],
        },
        "series": series,
        "channels": channels_breakdown,
        "categories": categories_breakdown,
        "top_products": top_products,
        "recent_orders": recent_orders,
        "live_counts": {
            "real_orders": real_order_count,
            "real_reservations": real_reservations_count,
            "real_conversations": real_conversations,
            "active_products": active_products_count,
            "indexed_vectors": indexed_vectors,
        },
    }
    with _ANALYTICS_CACHE_LOCK:
        if len(_ANALYTICS_CACHE) > 256:
            _ANALYTICS_CACHE.clear()
        _ANALYTICS_CACHE[freshness_key] = (
            time.monotonic() + _ANALYTICS_CACHE_TTL_SECONDS,
            copy.deepcopy(result),
        )
    return result
