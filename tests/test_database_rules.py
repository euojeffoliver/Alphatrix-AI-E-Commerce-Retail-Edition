"""O banco recusa sozinho valor errado, as migracoes dao no mesmo banco que o codigo e o antigo e limpo."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError

from app.database import models as m
from app.database.base import Base, utc_now
from app.services import ai_quality_service as quality
from app.services.auth_service import has_admin_user

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db(seeded_client: TestClient) -> Iterator[Any]:
    with seeded_client.app.state.db_manager.session_factory() as session:
        yield session


def _shape(url: str) -> dict[str, dict[str, Any]]:
    engine = create_engine(url)
    seen = inspect(engine)
    tables = {}
    for table in seen.get_table_names():
        if table == "alembic_version":
            continue
        unique = {tuple(item["column_names"]) for item in seen.get_unique_constraints(table)}
        indexes = {(tuple(item["column_names"]), bool(item["unique"])) for item in seen.get_indexes(table)}
        tables[table] = {
            "columns": {column["name"]: bool(column["nullable"]) for column in seen.get_columns(table)},
            "checks": {item["name"] for item in seen.get_check_constraints(table)},
            "indexes": {columns for columns, is_unique in indexes if not is_unique},
            # O mesmo efeito pode vir de UNIQUE na tabela ou de indice unico
            "unique": unique | {columns for columns, is_unique in indexes if is_unique},
            "links": {
                (tuple(link["constrained_columns"]), link["referred_table"]) for link in seen.get_foreign_keys(table)
            },
        }
    engine.dispose()
    return tables


def test_migrations_and_models_build_the_same_database(tmp_path: Path) -> None:
    """O banco de desenvolvimento nasce do codigo e o da loja nasce das migracoes."""
    by_migrations, by_models = f"sqlite:///{tmp_path / 'a.db'}", f"sqlite:///{tmp_path / 'b.db'}"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", by_migrations)
    command.upgrade(config, "head")
    engine = create_engine(by_models)
    Base.metadata.create_all(engine)
    engine.dispose()
    migrated, modelled = _shape(by_migrations), _shape(by_models)
    assert migrated.keys() == modelled.keys()
    different = {
        (table, part): (migrated[table][part], expected)
        for table, parts in modelled.items()
        for part, expected in parts.items()
        if migrated[table][part] != expected
    }
    assert not different
    # Desfazer a ultima tambem funciona
    command.downgrade(config, "0021")
    assert "pending_inbound_messages" not in _shape(by_migrations)


def _order(number: str, **values: Any) -> m.Order:
    data = {
        "order_number": number, "user_id": 1, "subtotal": Decimal("100"), "shipping_fee": Decimal("10.10"),
        "discount_amount": Decimal("0.30"), "total_amount": Decimal("109.80"), "shipping_address": "Rua A",
    }
    return m.Order(**{**data, **values})


@pytest.mark.parametrize(
    ("values", "rule"),
    [
        ({"total_amount": Decimal("109.79")}, "ck_orders_total_adds_up"),
        ({"discount_amount": Decimal("-5"), "total_amount": Decimal("115.10")}, "ck_orders_discount_non_negative"),
    ],
)
def test_order_that_does_not_add_up_is_refused(db: Any, values: dict[str, Any], rule: str) -> None:
    db.add(_order("AX-CERTO"))
    db.commit()
    db.add(_order("AX-ERRADO", **values))
    with pytest.raises(IntegrityError, match=rule):
        db.commit()


def test_coupon_above_100_percent_is_refused(db: Any) -> None:
    db.add(m.Coupon(code="FIXO", kind="fixed", value=Decimal("150")))
    db.commit()
    db.add(m.Coupon(code="DEMAIS", kind="percent", value=Decimal("101")))
    with pytest.raises(IntegrityError, match="ck_coupons_percent_up_to_100"):
        db.commit()


def test_one_payment_never_pays_two_orders(db: Any) -> None:
    orders = [_order("AX-1"), _order("AX-2"), _order("AX-3"), _order("AX-4")]
    db.add_all(orders)
    db.flush()
    for order, payment in zip(orders, (None, None, "77", "77"), strict=True):
        db.add(
            m.PaymentTransaction(
                order_id=order.id, external_reference=order.order_number, provider_payment_id=payment, amount=1
            )
        )
    with pytest.raises(IntegrityError, match="provider_payment_id"):
        db.commit()


def test_login_page_does_not_count_every_account(db: Any) -> None:
    ran: list[str] = []
    listen = lambda *args: ran.append(args[2])  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listen)
    assert has_admin_user(db)
    event.remove(db.get_bind(), "before_cursor_execute", listen)
    assert "LIMIT" in ran[-1] and "count" not in ran[-1].lower()


def test_search_does_not_load_the_vectors_it_will_not_use(db: Any) -> None:
    from app.services.hybrid_search_service import HybridSearchService

    ran: list[str] = []
    listen = lambda *args: ran.append(args[2])  # noqa: E731
    event.listen(db.get_bind(), "before_cursor_execute", listen)
    found = HybridSearchService().search(db, query="cafeteira")
    event.remove(db.get_bind(), "before_cursor_execute", listen)
    assert found["total"] and not [sql for sql in ran[:2] if "embedding_json" in sql]


def _old(db: Any, row: Any, days: int) -> Any:
    db.add(row)
    db.flush()
    dates = {name: utc_now() - timedelta(days=days) for name in ("created_at", "updated_at") if hasattr(type(row), name)}
    db.execute(update(type(row)).where(type(row).id == row.id).values(dates))
    db.commit()
    return row.id


def _exists(db: Any, model: Any, row_id: int) -> bool:
    return db.scalar(select(func.count(model.id)).where(model.id == row_id)) == 1


def test_old_technical_records_are_cleaned(db: Any) -> None:
    def notice(status: str) -> m.NotificationDispatchLog:
        return m.NotificationDispatchLog(event_type="x", department="vendas", recipient_name="A", recipient_phone="1", message="oi", provider="wuzapi", status=status)

    def event_seen(name: str) -> m.WebhookProcessedEvent:
        return m.WebhookProcessedEvent(provider="wuzapi", event_id=name, payload_hash="")

    gone = [
        (m.NotificationDispatchLog, _old(db, notice("sent"), 181)),
        (m.WebhookProcessedEvent, _old(db, event_seen("velho"), 401)),
        (m.Cart, _old(db, m.Cart(session_token="visitante-velho", status="active"), 91)),
    ]
    kept = [
        (m.NotificationDispatchLog, _old(db, notice("pending_retry"), 181)),
        (m.NotificationDispatchLog, _old(db, notice("sent"), 179)),
        (m.WebhookProcessedEvent, _old(db, event_seen("recente"), 390)),
        (m.Cart, _old(db, m.Cart(session_token="visitante-novo", status="active"), 89)),
        (m.Cart, _old(db, m.Cart(session_token="com-conta", status="abandoned", user_id=1), 500)),
        (m.Cart, _old(db, m.Cart(session_token="virou-pedido", status="converted"), 500)),
        (m.AuditLog, _old(db, m.AuditLog(action="x", entity_type="y"), 3000)),
    ]
    quality.delete_old(db)
    assert not [row for row in gone if _exists(db, *row)]
    assert not [row for row in kept if not _exists(db, *row)]


def test_conversations_are_kept_until_the_store_chooses_a_limit(db: Any) -> None:
    def talk(name: str, days: int) -> int:
        row_id = _old(db, m.Conversation(session_id=name, channel="whatsapp_wuzapi"), days)
        _old(db, m.Message(conversation_id=row_id, sender="user", content="oi"), days)
        return row_id

    old, recent, waiting = talk("a", 400), talk("b", 300), talk("c", 400)
    db.add(m.HumanHandoff(conversation_id=waiting, reason="ajuda", priority="high", status="pending", context_summary="x"))
    db.commit()
    quality.delete_old(db)
    assert _exists(db, m.Conversation, old)
    from app.services.panel_settings_service import set_panel_setting

    set_panel_setting(db, quality.SETTING_KEY, {"keep_conversations_days": 365})
    db.commit()
    quality.delete_old(db)
    assert not _exists(db, m.Conversation, old)
    assert not db.scalar(select(func.count(m.Message.id)).where(m.Message.conversation_id == old))
    assert _exists(db, m.Conversation, recent) and _exists(db, m.Conversation, waiting)
