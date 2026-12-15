"""Metricas gerenciais reais do painel administrativo calculadas a partir do banco de dados."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.database.models import (
    Category,
    Conversation,
    Customer,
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


def build_admin_analytics(
    db: Session,
    *,
    period: str = "7d",
    channel: str = "all",
    indexed_vectors: int = 0,
) -> dict[str, Any]:
    """Calcula metricas gerenciais 100% reais a partir dos registros do banco de dados."""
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

    all_orders = (
        db.scalars(
            select(Order)
            .options(
                joinedload(Order.items).joinedload(OrderItem.product).joinedload(Product.category),
                joinedload(Order.user),
                joinedload(Order.customer),
            )
            .order_by(Order.created_at.desc(), Order.id.desc())
        )
        .unique()
        .all()
    )
    all_reservations = (
        db.scalars(
            select(Reservation)
            .options(
                joinedload(Reservation.product).joinedload(Product.category),
                joinedload(Reservation.customer),
                joinedload(Reservation.user),
            )
            .order_by(Reservation.created_at.desc(), Reservation.id.desc())
        )
        .unique()
        .all()
    )

    real_order_count = len(all_orders)
    real_reservations_count = len(all_reservations)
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

    # Pedidos e reservas dentro da janela selecionada
    period_orders = [
        o for o in all_orders
        if _ensure_utc(o.created_at) >= window_start and o.status != "cancelled"
    ]
    prev_orders = [
        o for o in all_orders
        if prev_start <= _ensure_utc(o.created_at) < window_start and o.status != "cancelled"
    ]
    period_reservations = [
        r for r in all_reservations
        if _ensure_utc(r.created_at) >= window_start and r.status != "cancelled"
    ]

    # Quebra real por canal
    store_revenue_all = round(
        sum(float(Decimal(o.total_amount)) for o in period_orders), 2
    )
    store_orders_count = len(period_orders)
    wa_orders_count = len(period_reservations)
    wa_revenue_est = 0.0  # Reservas são retiradas/pagas no balcão; não infla faturamento pago

    filtered_orders = period_orders if norm_channel in {"all", "store"} else []
    filtered_reservations = period_reservations if norm_channel in {"all", "whatsapp"} else []

    total_revenue = round(
        sum(float(Decimal(o.total_amount)) for o in filtered_orders), 2
    )
    total_orders = len(filtered_orders) + len(filtered_reservations)
    avg_ticket = round(total_revenue / len(filtered_orders), 2) if filtered_orders else 0.0

    # Clientes atendidos no periodo/canal
    store_buyers = {o.user_id for o in period_orders}
    wa_customers = wa_conversations + len({r.customer_id or r.session_id for r in period_reservations if (r.customer_id or r.session_id)})
    store_customers = max(len(store_buyers), total_customers_db)
    if norm_channel == "whatsapp":
        total_customers = wa_customers
    elif norm_channel == "store":
        total_customers = store_customers
    else:
        total_customers = wa_customers + store_customers

    prev_rev = round(
        sum(float(Decimal(o.total_amount)) for o in prev_orders), 2
    ) if norm_channel in {"all", "store"} else 0.0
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
        1 for o in filtered_orders if o.status in {"confirmed", "paid", "delivered", "completed", "ready_for_pickup"}
    ) + sum(1 for r in filtered_reservations if r.status in {"active", "confirmed", "completed"})
    satisfaction_rate = (
        round((completed_count / total_orders) * 100.0, 1) if total_orders > 0 else 0.0
    )

    # Serie temporal real distribuida pelas janelas do periodo
    buckets = _build_buckets(norm_period, now)
    series: list[dict[str, Any]] = []
    for label, b_start, b_end in buckets:
        b_orders = [
            o for o in filtered_orders if b_start <= _ensure_utc(o.created_at) < b_end
        ]
        b_res = [
            r for r in filtered_reservations if b_start <= _ensure_utc(r.created_at) < b_end
        ]
        b_rev = round(sum(float(Decimal(o.total_amount)) for o in b_orders), 2)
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

    # Ranking real de produtos e categorias a partir dos OrderItems (e reservas quando aplicavel)
    prod_agg: dict[int, dict[str, Any]] = {}
    cat_totals: dict[str, float] = {}

    for order in filtered_orders:
        for it in order.items:
            p = it.product
            cat_name = p.category.name if (p is not None and p.category is not None) else "Geral"
            line_rev = float(Decimal(it.line_total))
            cat_totals[cat_name] = cat_totals.get(cat_name, 0.0) + line_rev

            entry = prod_agg.setdefault(
                it.product_id,
                {
                    "sku": it.product_sku,
                    "name": it.product_name,
                    "category": cat_name,
                    "image_url": (p.image_url if p and p.image_url else "/static/images/favicon.svg"),
                    "price": float(Decimal(it.unit_price)),
                    "stock": p.inventory.quantity_available if (p and p.inventory) else 0,
                    "units_sold": 0,
                    "revenue": 0.0,
                },
            )
            entry["units_sold"] += int(it.quantity)
            entry["revenue"] = round(entry["revenue"] + line_rev, 2)

    ranked_products = sorted(
        prod_agg.values(),
        key=lambda item: (item["units_sold"], item["revenue"]),
        reverse=True,
    )
    top_products = ranked_products[:5]
    max_units = max((p["units_sold"] for p in top_products), default=1)
    for prod_item in top_products:
        prod_item["bar_pct"] = max(14, int(round((prod_item["units_sold"] / max_units) * 100)))

    grand_cat = sum(cat_totals.values())
    palette = ["#0b3d91", "#f59e0b", "#16a34a", "#2563eb", "#7c3aed"]
    categories_breakdown = (
        [
            {
                "name": cat_name,
                "revenue": round(val, 2),
                "share": max(1, int(round((val / grand_cat) * 100))),
                "color": palette[idx % len(palette)],
            }
            for idx, (cat_name, val) in enumerate(
                sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)
            )
        ]
        if grand_cat > 0
        else []
    )

    # Feed real de pedidos e reservas recentes
    feed_entries: list[tuple[datetime, dict[str, Any]]] = []
    if norm_channel in {"all", "store"}:
        for order in all_orders[:12]:
            customer_name = (
                order.user.full_name
                if order.user
                else (order.customer.name if order.customer else "Cliente AKITEM")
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
        for res in all_reservations[:12]:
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

    return {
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
