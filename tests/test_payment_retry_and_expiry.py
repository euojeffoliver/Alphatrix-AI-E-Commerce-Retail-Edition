"""Regressao: recusa seguida de aprovacao, expiracao de pedido nao pago e pagamentos fora do prazo."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import utc_now
from app.database.models import (
    Inventory,
    MercadoPagoConnection,
    NotificationDispatchLog,
    Order,
    OrderItem,
    PaymentTransaction,
    Product,
    Reservation,
    User,
)
from app.exceptions import DomainValidationError
from app.services import mercadopago_service as mp
from app.services.security import encrypt_secret
from app.services import order_service
from tests.seed_fixtures import seed_database

ORDER_NUMBER = "AX-REGRESSAO-1"


@pytest.fixture()
def shop(test_app: FastAPI, test_settings: Settings) -> Iterator[SimpleNamespace]:
    """Loja com Mercado Pago real (API mockada) e um pedido pendente que ja baixou 1 unidade."""
    manager = test_app.state.db_manager
    manager.init_db()
    with manager.session_factory() as db:
        seed_database(db, settings=test_settings)
        product = db.scalar(select(Product).order_by(Product.id))
        user = db.scalar(select(User).order_by(User.id))
        inventory = db.scalar(select(Inventory).where(Inventory.product_id == product.id))
        inventory.quantity_available = 4
        inventory.quantity_reserved = 0
        db.add(
            MercadoPagoConnection(
                connection_mode="production_token",
                mp_user_id="501",
                sandbox_enabled=False,
                is_active=True,
                checkout_enabled=True,
                access_token_enc=encrypt_secret("APP_USR-test", test_settings),
            )
        )
        order = Order(
            order_number=ORDER_NUMBER,
            user_id=user.id,
            status="pending",
            subtotal=product.price,
            total_amount=product.price,
            shipping_address="Rua Teste, 1",
            payment_method="mercadopago_checkout",
            payment_status="pending",
        )
        order.items.append(
            OrderItem(
                product_id=product.id,
                product_name=product.name,
                product_sku=product.sku,
                quantity=1,
                unit_price=product.price,
                line_total=product.price,
            )
        )
        db.add(order)
        db.flush()
        tx = PaymentTransaction(
            environment="production",
            order_id=order.id,
            external_reference=ORDER_NUMBER,
            payment_method="mercadopago_checkout",
            amount=product.price,
            checkout_url="https://mercadopago.test/pagar",
        )
        db.add(tx)
        db.commit()
        yield SimpleNamespace(
            db=db, settings=test_settings, order=order, tx=tx, inventory=inventory, user=user
        )


def _event(
    shop: SimpleNamespace, payment_id: str, status: str, detail: str = "", **overrides: object
) -> dict:
    """Entrega um webhook cujo pagamento consultado na API esta no status informado."""
    body = {
        "status": status,
        "status_detail": detail,
        "external_reference": ORDER_NUMBER,
        "transaction_amount": float(shop.order.total_amount),
        "currency_id": "BRL",
        "collector_id": 501,
        "live_mode": True,
        **overrides,
    }
    result = mp.reconcile_mercadopago_payment(
        shop.db,
        shop.settings,
        data_id=payment_id,
        event_id=f"evt-{uuid4()}",
        mp_transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=body)),
    )
    shop.db.expire_all()
    return result


def _age_order(shop: SimpleNamespace, **delta: int) -> None:
    shop.order.created_at = utc_now() - timedelta(**delta)
    shop.db.commit()


def _expire(shop: SimpleNamespace) -> list[str]:
    expired = mp.expire_unpaid_online_orders(shop.db, shop.settings)
    shop.db.expire_all()
    return expired


def _review_alerts(db: Session) -> int:
    logs = db.scalars(select(NotificationDispatchLog)).all()
    return sum("PRECISA DE REVISAO" in log.message for log in logs)


@pytest.mark.parametrize("failed_status", ["rejected", "cancelled"])
def test_failed_attempt_then_approval_confirms_order(shop: SimpleNamespace, failed_status: str) -> None:
    _event(shop, "1", failed_status)
    assert (shop.order.status, shop.order.payment_status) == ("pending", "pending")
    assert shop.tx.status == failed_status
    assert shop.inventory.quantity_available == 4

    result = _event(shop, "2", "approved")
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "paid")
    assert shop.inventory.quantity_available == 4
    assert result["requires_review"] is False


def test_unpaid_order_expires_once_and_returns_stock(shop: SimpleNamespace) -> None:
    _age_order(shop, minutes=shop.settings.mercadopago_order_ttl_minutes + 1)
    assert _expire(shop) == []  # ainda na folga de 5 minutos

    _age_order(shop, minutes=shop.settings.mercadopago_order_ttl_minutes + 6)
    assert _expire(shop) == [ORDER_NUMBER]
    assert _expire(shop) == []
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "failed")
    assert shop.inventory.quantity_available == 5

    # Recusa atrasada nao reabre o pedido nem devolve estoque de novo
    _event(shop, "1", "rejected")
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "failed")
    assert shop.inventory.quantity_available == 5


def test_expiry_also_expires_linked_reservation(shop: SimpleNamespace) -> None:
    reservation = Reservation(
        reservation_code="RES-REGRESSAO",
        product_id=shop.order.items[0].product_id,
        order_id=shop.order.id,
        quantity=1,
        status="converted",
    )
    shop.db.add(reservation)
    _age_order(shop, hours=2)
    _expire(shop)
    assert reservation.status == "expired"

    _event(shop, "1", "approved")
    assert reservation.status == "completed"


@pytest.mark.parametrize(
    ("status", "detail"), [("in_process", "pending_contingency"), ("pending", "pending_waiting_payment")]
)
def test_slow_payment_holds_order_up_to_seven_days(
    shop: SimpleNamespace, status: str, detail: str
) -> None:
    _event(shop, "1", status, detail)
    _age_order(shop, days=3)
    assert _expire(shop) == []
    _age_order(shop, days=8)
    assert _expire(shop) == [ORDER_NUMBER]


def test_waiting_pix_holds_order_until_the_code_expires(shop: SimpleNamespace) -> None:
    """Pix gerado e nao pago segura o pedido enquanto o codigo vale (24h), nao por 7 dias."""
    _event(shop, "1", "pending", "pending_waiting_transfer")
    _age_order(shop, hours=24)
    assert _expire(shop) == []
    _age_order(shop, hours=27)
    assert _expire(shop) == [ORDER_NUMBER]


def test_pix_paid_hours_later_confirms_the_order(shop: SimpleNamespace) -> None:
    _event(shop, "1", "pending", "pending_waiting_transfer")
    _age_order(shop, hours=20)
    _expire(shop)
    result = _event(shop, "1", "approved")
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "paid")
    assert result["requires_review"] is False


def test_expired_pix_releases_the_order(shop: SimpleNamespace) -> None:
    _event(shop, "1", "pending", "pending_waiting_transfer")
    _event(shop, "1", "cancelled", "expired")
    _age_order(shop, hours=2)
    assert _expire(shop) == [ORDER_NUMBER]


def test_paid_order_never_expires(shop: SimpleNamespace) -> None:
    _event(shop, "1", "approved")
    _age_order(shop, days=30)
    assert _expire(shop) == []
    assert shop.order.status == "confirmed"


def test_late_approval_reopens_order_when_stock_exists(shop: SimpleNamespace) -> None:
    _age_order(shop, hours=2)
    _expire(shop)
    result = _event(shop, "1", "approved")
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "paid")
    assert shop.inventory.quantity_available == 4
    assert result["requires_review"] is False


def test_late_approval_without_stock_alerts_staff(shop: SimpleNamespace) -> None:
    _age_order(shop, hours=2)
    _expire(shop)
    shop.inventory.quantity_available = 0
    shop.db.commit()

    result = _event(shop, "1", "approved")
    assert result["requires_review"] is True
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "paid")
    assert shop.inventory.quantity_available == 0
    assert _review_alerts(shop.db) == 1

    # Estorno manual posterior nao devolve um estoque que nunca foi baixado
    _event(shop, "1", "refunded")
    assert shop.order.payment_status == "refunded"
    assert shop.inventory.quantity_available == 0


def test_approval_does_not_reopen_order_cancelled_by_store(shop: SimpleNamespace) -> None:
    shop.order.status = "cancelled"
    shop.db.commit()
    result = _event(shop, "1", "approved")
    assert result["requires_review"] is True
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "paid")
    assert _review_alerts(shop.db) == 1


def test_second_payment_alerts_once_and_its_refund_keeps_order(shop: SimpleNamespace) -> None:
    _event(shop, "1", "approved")
    assert _event(shop, "2", "approved")["status"] == "duplicate_payment"
    assert shop.tx.provider_payment_id == "1"
    assert _review_alerts(shop.db) == 1

    assert _event(shop, "2", "refunded")["status"] == "ignored_other_payment"
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "paid")

    _event(shop, "1", "refunded")
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "refunded")
    assert shop.inventory.quantity_available == 5


def test_customer_can_reach_checkout_again_only_while_pending(shop: SimpleNamespace) -> None:
    _event(shop, "1", "rejected")
    listed = order_service.list_user_orders(shop.db, user=shop.user).items
    assert listed[0].checkout_url == "https://mercadopago.test/pagar"
    _event(shop, "2", "approved")
    listed = order_service.list_user_orders(shop.db, user=shop.user).items
    assert listed[0].checkout_url is None


def test_preference_expires_with_the_order(shop: SimpleNamespace) -> None:
    shop.db.delete(shop.tx)
    shop.db.commit()
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "pref", "init_point": "https://mercadopago.test/novo"})

    mp.create_mercadopago_preference_for_order(
        shop.db,
        shop.settings,
        order=shop.order,
        payer_email="cliente@example.com",
        back_base_url="http://127.0.0.1:8000",
        transport=httpx.MockTransport(handler),
    )
    expected = mp.as_utc(shop.order.created_at) + timedelta(
        minutes=shop.settings.mercadopago_order_ttl_minutes
    )
    assert sent[0]["expires"] is True
    assert sent[0]["expiration_date_to"] == expected.isoformat(timespec="milliseconds")


def test_order_lock_targets_only_orders_on_postgres(shop: SimpleNamespace, monkeypatch) -> None:
    """PostgreSQL rejeita FOR UPDATE no lado opcional do LEFT JOIN com order_items."""
    compiled: list[str] = []
    original = shop.db.scalars

    def spy(statement, *args, **kwargs):
        compiled.append(str(statement.compile(dialect=postgresql.dialect())))
        return original(statement, *args, **kwargs)

    monkeypatch.setattr(shop.db, "scalars", spy)
    _event(shop, "1", "approved")
    locks = [sql for sql in compiled if "LEFT OUTER JOIN order_items" in sql and "FOR UPDATE" in sql]
    assert locks and all(sql.rstrip().endswith("FOR UPDATE OF orders") for sql in locks)


@pytest.mark.parametrize(
    "tampered",
    [
        {"collector_id": 999},
        {"collector_id": None},
        {"live_mode": False},
        {"transaction_amount": None},
        {"transaction_amount": 0.01},
        {"currency_id": "ARS"},
        {"currency_id": None},
    ],
)
def test_payment_that_does_not_match_the_charge_never_approves(
    shop: SimpleNamespace, tampered: dict
) -> None:
    with pytest.raises(DomainValidationError):
        _event(shop, "1", "approved", **tampered)
    shop.db.rollback()
    shop.db.expire_all()
    assert (shop.order.status, shop.order.payment_status) == ("pending", "pending")


def test_payment_to_new_account_does_not_approve_charge_from_previous_one(
    shop: SimpleNamespace,
) -> None:
    shop.tx.raw_metadata_json = {"mp_user_id": "777"}
    shop.db.commit()
    with pytest.raises(DomainValidationError):
        _event(shop, "1", "approved")


def test_chargeback_alerts_once_and_does_not_touch_stock(shop: SimpleNamespace) -> None:
    _event(shop, "1", "approved")
    assert _event(shop, "1", "in_mediation")["status"] == "dispute_recorded"
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "paid")

    assert _event(shop, "1", "charged_back")["status"] == "dispute_recorded"
    assert (shop.order.status, shop.order.payment_status) == ("confirmed", "refunded")
    assert shop.inventory.quantity_available == 4
    assert _review_alerts(shop.db) == 2

    # Outra tentativa recusada depois disso nao apaga a contestacao
    _event(shop, "2", "rejected")
    assert (shop.tx.status, shop.order.payment_status) == ("refunded", "refunded")

    result = _event(shop, "1", "approved")
    assert result["requires_review"] is True
    assert shop.order.payment_status == "paid"
    assert _event(shop, "1", "approved")["requires_review"] is False
    logs = shop.db.scalars(select(NotificationDispatchLog)).all()
    assert len(logs) == 1 + 3  # uma venda; mediacao, chargeback e reversao


def test_chargeback_before_confirmation_releases_stock(shop: SimpleNamespace) -> None:
    _event(shop, "1", "charged_back")
    assert (shop.order.status, shop.order.payment_status) == ("cancelled", "refunded")
    assert shop.inventory.quantity_available == 5
