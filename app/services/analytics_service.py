"""Metricas gerenciais reais do painel administrativo calculadas a partir do banco de dados."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import threading
import time
from typing import Any

from sqlalchemy import func, literal_column, select
from sqlalchemy.orm import Session, joinedload

from app.database.models import (
    Category,
    Conversation,
    Message,
    Inventory,
    Order,
    OrderItem,
    PaymentRefund,
    Product,
    ProductReview,
    Reservation,
)
from app.services.customer_metrics import people_metrics, reserved_on_whatsapp, sold_on_whatsapp
from app.services.order_admin_service import STATUS_LABELS, display_status, is_sale, refunded_amount
from app.timezone_utils import BRASILIA_TZ

_CHANNEL_LABELS = {"whatsapp": "WhatsApp", "store": "Loja Online"}
_CATEGORY_COLORS = ("#0b3d91", "#f59e0b", "#16a34a", "#2563eb", "#7c3aed")
_RECENT_ROWS = 12
_RECENT_SHOWN = 8
_PERIOD_META: dict[str, tuple[str, int]] = {
    "today": ("Hoje", 1),
    "7d": ("Últimos 7 dias", 7),
    "30d": ("Últimos 30 dias", 30),
    "90d": ("Últimos 90 dias", 90),
    "all": ("Últimos 12 meses", 365),
}

# Etapa do pedido -> filtro da lista de vendas recentes
_STATUS_FILTER: dict[str, str] = {
    "confirmed": "approved",
    "waiting_supplier": "pending",
    "arrived": "approved",
    "preparing": "packing",
    "ready_for_pickup": "pickup",
    "ready_for_courier": "packing",
}
_RECEIVES = {"pickup": " (retirar na loja)", "delivery": " (receber em casa)"}
_RESERVATION_LABELS: dict[str, tuple[str, str]] = {
    "active": ("pending", "Reservado"),
    "expired": ("cancelled", "Reserva vencida"),
    "completed": ("delivered", "Reserva concluída"),
    "cancelled": ("cancelled", "Reserva cancelada"),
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

    step_days = {"30d": 5, "90d": 15}.get(period, 30)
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


def period_start(period: str) -> datetime:
    """Inicio do periodo escolhido no Dashboard, no dia de Brasilia, como no relatorio."""
    now = datetime.now(BRASILIA_TZ)
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    end_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return end_day - timedelta(days=_PERIOD_META.get(period, _PERIOD_META["7d"])[1])


@dataclass(frozen=True)
class _Scope:
    """O periodo e o canal que o gestor escolheu."""

    period: str
    channel: str
    now: datetime

    @property
    def days(self) -> int:
        return _PERIOD_META[self.period][1]

    @property
    def start(self) -> datetime:
        # Em UTC para o banco: o SQLite guarda a data sem o fuso
        return period_start(self.period).astimezone(timezone.utc)

    def only_channel(self, on_whatsapp: Any) -> list[Any]:
        """Filtro do canal; vazio quando o gestor quer ver todos."""
        return {"whatsapp": [on_whatsapp], "store": [~on_whatsapp]}.get(self.channel, [])


def build_admin_analytics(
    db: Session,
    *,
    period: str = "7d",
    channel: str = "all",
    indexed_vectors: int = 0,
) -> dict[str, Any]:
    """Numeros da tela inicial, calculados do banco e guardados por 20 segundos."""
    scope = _Scope(
        period=period if period in _PERIOD_META else "7d",
        channel=channel if channel in {"all", "whatsapp", "store"} else "all",
        now=datetime.now(BRASILIA_TZ),
    )
    counts, marks = _database_state(db)
    cache_key = (scope.period, scope.channel, indexed_vectors, *marks)
    cached = _from_cache(cache_key)
    if cached is not None:
        return cached

    every_sale = _sales(db, scope)
    sales = every_sale if scope.channel == "all" else [
        sale for sale in every_sale if sale.on_whatsapp == (scope.channel == "whatsapp")
    ]
    buckets = _build_buckets(scope.period, scope.now)
    people = people_metrics(
        db, start=scope.start, windows=[(since, until) for _, since, until in buckets], channel=scope.channel
    )
    series = _series(sales, buckets)
    result = {
        "period": scope.period,
        "period_label": _PERIOD_META[scope.period][0],
        "channel": scope.channel,
        "kpis": {
            "revenue": _net(sales),
            "revenue_delta": _revenue_delta(db, scope, sales),
            "orders": len(sales),
            "avg_ticket": _average_ticket(sales),
            "customers": people["customers"],
            "customers_whatsapp": people["whatsapp"],
            "customers_site": people["site"],
            "customers_only_bought": people["only_bought"],
            "talked": people["talked"],
            "bought_after_talking": people["bought_after_talking"],
            # Sem conversa no periodo nao ha o que medir: None, e nao zero
            "conversion_rate": (
                round(people["bought_after_talking"] / people["talked"] * 100, 1) if people["talked"] else None
            ),
            "reviews": _reviews(db, scope),
        },
        "sparklines": {
            "revenue": [point["revenue"] for point in series],
            "orders": [point["orders"] for point in series],
            "customers": people["by_window"],
        },
        "series": series,
        "channels": _channels(every_sale),
        "categories": _categories(db, scope) if sales else [],
        "top_products": _top_products(db, scope) if sales else [],
        "recent_orders": _recent_movement(db, scope),
        "live_counts": {**counts, "indexed_vectors": indexed_vectors},
    }
    _to_cache(cache_key, result)
    return result


# Cache: vale enquanto nada mudou no banco


def _database_state(db: Session) -> tuple[dict[str, int], tuple[Any, ...]]:
    """Totais da loja e as marcas que mudam quando entra pedido, estorno, conversa ou avaliacao."""
    orders = db.execute(select(func.count(Order.id), func.max(Order.id), func.max(Order.updated_at))).one()
    reservations = db.execute(
        select(func.count(Reservation.id), func.max(Reservation.id), func.max(Reservation.updated_at))
    ).one()
    reviews = db.execute(select(func.count(ProductReview.id), func.max(ProductReview.updated_at))).one()
    counts = {
        "real_orders": int(orders[0] or 0),
        "real_reservations": int(reservations[0] or 0),
        "real_conversations": int(db.scalar(select(func.count(Conversation.id))) or 0),
        "active_products": int(
            db.scalar(select(func.count(Product.id)).where(Product.is_active.is_(True))) or 0
        ),
    }
    # Estorno parcial nao mexe no pedido, mas muda o faturamento
    refunded = db.scalar(select(func.sum(PaymentRefund.amount)).where(PaymentRefund.status == "approved"))
    bind = db.get_bind()
    marks = (
        f"{id(bind)}:{bind.url}" if bind is not None else "session",
        *(str(value) for row in (orders, reservations, reviews) for value in row),
        *counts.values(),
        str(refunded or 0),
        db.scalar(select(func.max(Message.id))),
    )
    return counts, marks


def _from_cache(key: tuple[Any, ...]) -> dict[str, Any] | None:
    with _ANALYTICS_CACHE_LOCK:
        cached = _ANALYTICS_CACHE.get(key)
        if cached is None or cached[0] <= time.monotonic():
            return None
        return copy.deepcopy(cached[1])


def _to_cache(key: tuple[Any, ...], result: dict[str, Any]) -> None:
    with _ANALYTICS_CACHE_LOCK:
        if len(_ANALYTICS_CACHE) > 256:
            _ANALYTICS_CACHE.clear()
        _ANALYTICS_CACHE[key] = (time.monotonic() + _ANALYTICS_CACHE_TTL_SECONDS, copy.deepcopy(result))


# Dinheiro


def _sales(db: Session, scope: _Scope) -> list[Any]:
    return list(
        db.execute(
            select(
                Order.created_at,
                Order.total_amount.label("total"),
                refunded_amount.label("refunded"),
                sold_on_whatsapp.label("on_whatsapp"),
            ).where(Order.created_at >= scope.start, is_sale)
        )
    )


def _money(value: Any) -> float:
    return round(float(Decimal(value or 0)), 2)


def _net(sales: list[Any]) -> float:
    """Faturamento: o vendido menos o estornado."""
    return _money(sum((Decimal(sale.total) - Decimal(sale.refunded or 0) for sale in sales), Decimal("0")))


def _average_ticket(sales: list[Any]) -> float:
    sold = _money(sum((Decimal(sale.total) for sale in sales), Decimal("0")))
    return round(sold / len(sales), 2) if sales else 0.0


def _revenue_delta(db: Session, scope: _Scope, sales: list[Any]) -> str:
    """Compara com o periodo anterior do mesmo tamanho."""
    before = _money(
        db.scalar(
            select(func.sum(Order.total_amount - refunded_amount)).where(
                Order.created_at >= scope.start - timedelta(days=scope.days),
                Order.created_at < scope.start,
                is_sale,
                *scope.only_channel(sold_on_whatsapp),
            )
        )
    )
    revenue = _net(sales)
    if before > 0 and revenue >= 0:
        change = (revenue - before) / before * 100.0
        return f"{'+' if change >= 0 else ''}{change:.1f}".replace(".", ",") + "% vs. período anterior"
    if revenue > 0:
        return "Receita registrada no período"
    return "Tudo que foi vendido voltou em estorno" if sales else "Sem vendas no período"


def _series(sales: list[Any], buckets: list[tuple[str, datetime, datetime]]) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for label, since, until in buckets:
        inside = [sale for sale in sales if since <= _ensure_utc(sale.created_at) < until]
        points.append(
            {
                "label": label,
                "revenue": _net(inside),
                "orders": len(inside),
                "avg_ticket": _average_ticket(inside),
            }
        )
    return points


def _channels(every_sale: list[Any]) -> list[dict[str, Any]]:
    """Divisao por canal: do dinheiro; sem dinheiro no periodo, da quantidade."""
    whatsapp = [sale for sale in every_sale if sale.on_whatsapp]
    store = [sale for sale in every_sale if not sale.on_whatsapp]
    part, whole = _net(whatsapp), _net(whatsapp) + _net(store)
    if whole <= 0:
        part, whole = len(whatsapp), len(every_sale)
    share = int(round(part / whole * 100)) if whole else 0
    return [
        {
            "id": channel,
            "label": _CHANNEL_LABELS[channel],
            "share": channel_share,
            "revenue": _net(sales),
            "orders": len(sales),
            "color": color,
        }
        for channel, sales, channel_share, color in (
            ("whatsapp", whatsapp, share, "#16a34a"),
            ("store", store, 100 - share if whole else 0, "#0b3d91"),
        )
    ]


# Produtos e avaliacoes


def _reviews(db: Session, scope: _Scope) -> dict[str, Any]:
    # Toda nota recebida conta: recusar um comentario nao pode melhorar a media
    average, count = db.execute(
        select(func.avg(ProductReview.rating), func.count(ProductReview.id))
        .join(Order, Order.id == ProductReview.order_id)
        .where(ProductReview.created_at >= scope.start, *scope.only_channel(sold_on_whatsapp))
    ).one()
    return {"count": int(count or 0), "average": round(float(average), 1) if count else None}


def _top_products(db: Session, scope: _Scope) -> list[dict[str, Any]]:
    units, revenue = func.sum(OrderItem.quantity), func.sum(OrderItem.line_total)
    rows = db.execute(
        select(
            func.max(OrderItem.product_sku).label("sku"),
            func.max(OrderItem.product_name).label("name"),
            func.max(Category.name).label("category"),
            func.max(Product.image_url).label("image_url"),
            func.max(OrderItem.unit_price).label("unit_price"),
            func.max(Inventory.quantity_available).label("stock"),
            units.label("units"),
            revenue.label("revenue"),
        )
        .select_from(OrderItem)
        .join(Order, OrderItem.order_id == Order.id)
        .outerjoin(Product, OrderItem.product_id == Product.id)
        .outerjoin(Category, Product.category_id == Category.id)
        .outerjoin(Inventory, Inventory.product_id == Product.id)
        .where(Order.created_at >= scope.start, is_sale, *scope.only_channel(sold_on_whatsapp))
        .group_by(OrderItem.product_id)
        .order_by(units.desc(), revenue.desc())
        .limit(5)
    ).all()
    most = max((int(row.units or 0) for row in rows), default=1) or 1
    return [
        {
            "sku": row.sku,
            "name": row.name,
            "category": row.category or "Geral",
            "image_url": row.image_url or "/static/images/favicon.svg",
            "price": float(Decimal(row.unit_price or 0)),
            "stock": int(row.stock or 0),
            "units_sold": int(row.units or 0),
            "revenue": _money(row.revenue),
            "bar_pct": max(14, int(round(int(row.units or 0) / most * 100))),
        }
        for row in rows
    ]


def _categories(db: Session, scope: _Scope) -> list[dict[str, Any]]:
    # Texto fixo, e nao parametro: o PostgreSQL trataria os dois `coalesce` como contas diferentes
    category = func.coalesce(Category.name, literal_column("'Geral'"))
    revenue = func.sum(OrderItem.line_total)
    rows = db.execute(
        select(category.label("name"), revenue.label("revenue"))
        .select_from(OrderItem)
        .join(Order, OrderItem.order_id == Order.id)
        .outerjoin(Product, OrderItem.product_id == Product.id)
        .outerjoin(Category, Product.category_id == Category.id)
        .where(Order.created_at >= scope.start, is_sale, *scope.only_channel(sold_on_whatsapp))
        .group_by(category)
        .order_by(revenue.desc())
    ).all()
    whole = sum(float(row.revenue or 0) for row in rows)
    if whole <= 0:
        return []
    return [
        {
            "name": str(row.name or "Geral"),
            "revenue": _money(row.revenue),
            "share": max(1, int(round(float(row.revenue or 0) / whole * 100))),
            "color": _CATEGORY_COLORS[position % len(_CATEGORY_COLORS)],
        }
        for position, row in enumerate(rows)
    ]


# Pedidos e reservas recentes


def _recent_movement(db: Session, scope: _Scope) -> list[dict[str, Any]]:
    entries = _recent_orders(db, scope) + _recent_reservations(db, scope)
    entries.sort(key=lambda entry: entry[0], reverse=True)
    return [entry for _, entry in entries[:_RECENT_SHOWN]]


def _recent_orders(db: Session, scope: _Scope) -> list[tuple[datetime, dict[str, Any]]]:
    rows = (
        db.execute(
            select(Order, sold_on_whatsapp)
            .options(joinedload(Order.items), joinedload(Order.user), joinedload(Order.customer))
            .where(*scope.only_channel(sold_on_whatsapp))
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(_RECENT_ROWS)
        )
        .unique()
        .all()
    )
    entries = []
    for order, on_whatsapp in rows:
        step = display_status(order)
        entries.append(
            _movement(
                scope,
                code=order.order_number,
                customer=order.user.full_name if order.user else order.customer.name if order.customer else "Cliente",
                on_whatsapp=on_whatsapp,
                items=", ".join(f"{item.quantity}x {item.product_name}" for item in order.items[:2]) or "Pedido na loja",
                amount=float(Decimal(order.total_amount)),
                status=(_STATUS_FILTER.get(step, step), STATUS_LABELS.get(step, step)),
                created_at=order.created_at,
            )
        )
    return entries


def _recent_reservations(db: Session, scope: _Scope) -> list[tuple[datetime, dict[str, Any]]]:
    rows = db.execute(
        select(Reservation, reserved_on_whatsapp)
        .options(joinedload(Reservation.product), joinedload(Reservation.customer), joinedload(Reservation.user))
        # A que virou pedido ja aparece como pedido
        .where(Reservation.order_id.is_(None), *scope.only_channel(reserved_on_whatsapp))
        .order_by(Reservation.created_at.desc(), Reservation.id.desc())
        .limit(_RECENT_ROWS)
    ).all()
    entries = []
    for reservation, on_whatsapp in rows:
        product = reservation.product
        account = reservation.customer.name if reservation.customer else (
            reservation.user.full_name if reservation.user else "Cliente"
        )
        entries.append(
            _movement(
                scope,
                code=reservation.reservation_code,
                customer=reservation.customer_name or account,
                on_whatsapp=on_whatsapp,
                items=f"{reservation.quantity}x {product.name if product else 'Produto reservado'}{_RECEIVES.get(reservation.fulfillment, '')}",
                amount=float((reservation.unit_price or (product.price if product else 0)) * reservation.quantity),
                status=_RESERVATION_LABELS.get(reservation.status, ("pending", reservation.status)),
                created_at=reservation.created_at,
            )
        )
    return entries


def _movement(
    scope: _Scope,
    *,
    code: str,
    customer: str,
    on_whatsapp: bool,
    items: str,
    amount: float,
    status: tuple[str, str],
    created_at: datetime,
) -> tuple[datetime, dict[str, Any]]:
    channel = "whatsapp" if on_whatsapp else "store"
    return _ensure_utc(created_at), {
        "order_code": f"#{code}",
        "customer_name": customer,
        "initials": _initials(customer),
        "channel": channel,
        "channel_label": _CHANNEL_LABELS[channel],
        "items_summary": items,
        "amount": amount,
        "status_key": status[0],
        "status_label": status[1],
        "time_ago": _format_time_ago(created_at, scope.now),
        "is_real": True,
    }
