"""Resumo do Dashboard: so dinheiro de verdade entra nos valores."""

from __future__ import annotations

from decimal import Decimal

from app.database.models import Order, PaymentRefund, PaymentTransaction
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/integrations/payments/summary"


def test_summary_leaves_tests_out_of_the_money(store: Store) -> None:  # noqa: F811
    store.add(1)
    order = store.checkout().json()
    with store.db() as db:
        db.query(PaymentTransaction).delete()
        for env, mode, status, amount in (
            ("production", "oauth_production", "approved", "100.00"),
            ("production", "oauth_production", "pending", "40.00"),
            ("sandbox", "sandbox_token", "approved", "500.00"),
            ("sandbox", "local_sandbox", "approved", "900.00"),
        ):
            # Cada pedido tem uma transacao so
            other = Order(order_number=f"AX-{mode}-{status}", user_id=order["user_id"], shipping_address="Rua A, 1",
                          subtotal=Decimal(amount), shipping_fee=0, total_amount=Decimal(amount))
            db.add(other)
            db.flush()
            db.add(PaymentTransaction(provider="mercadopago", environment=env, order_id=other.id,
                                      external_reference=other.order_number, amount=Decimal(amount), currency="BRL",
                                      status=status, raw_metadata_json={"connection_mode": mode}))
            if (env, status) == ("production", "approved"):
                db.add(PaymentRefund(order_id=other.id, provider_payment_id="1", idempotency_key="k",
                                     amount=Decimal("30.00"), reason="Teste", status="approved"))
        db.commit()
    assert store.client.get(URL).status_code == 403
    login_admin_with_2fa(store.client)
    data = store.client.get(URL, params={"period": "today"}).json()
    assert data == {
        "paid": "100.00", "paid_count": 1, "waiting": "40.00", "waiting_count": 1,
        "refunded": "30.00", "test_count": 2,
    }
