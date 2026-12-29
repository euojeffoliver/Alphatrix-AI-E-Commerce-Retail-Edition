"""Paginas de aviso apos o pagamento e escolha do link de checkout do Mercado Pago."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings
from app.database.models import MercadoPagoConnection, Order, PaymentTransaction, User
from app.services import mercadopago_service as mp
from app.services.mercadopago_connection import is_local_url
from app.services.security import encrypt_secret
from app.services.rate_limiter import SlidingWindowRateLimiter
from tests.seed_fixtures import TEST_CUSTOMER_EMAIL, login_customer_with_2fa

NUMBER = "AX-RESULTADO-1"
URL = f"/checkout/mercadopago/resultado/{NUMBER}"
CHECKOUT_URL = "https://mercadopago.test/pagar"


@pytest.fixture()
def shop(seeded_client: TestClient) -> TestClient:
    """Pedido pendente do cliente de teste, com a API do Mercado Pago mockada em `payments`."""
    app = seeded_client.app
    app.state.payments = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/payments/search":
            assert request.url.params["external_reference"] == NUMBER
            return httpx.Response(200, json={"results": app.state.payments})
        found = [p for p in app.state.payments if request.url.path == f"/v1/payments/{p['id']}"]
        return httpx.Response(200, json=found[0]) if found else httpx.Response(404, json={})

    app.state.mercadopago_http_transport = httpx.MockTransport(handler)
    with app.state.db_manager.session_factory() as db:
        user = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
        order = Order(
            order_number=NUMBER,
            user_id=user.id,
            status="pending",
            subtotal=50,
            total_amount=50,
            shipping_address="Rua Teste, 1",
            payment_method="mercadopago_checkout",
            payment_status="pending",
        )
        db.add(order)
        db.flush()
        db.add_all(
            [
                PaymentTransaction(
                    order_id=order.id, external_reference=NUMBER, amount=50, checkout_url=CHECKOUT_URL
                ),
                MercadoPagoConnection(
                    connection_mode="sandbox_token",
                    mp_user_id="501",
                    sandbox_enabled=True,
                    is_active=True,
                    checkout_enabled=True,
                    access_token_enc=encrypt_secret("APP_USR-teste", app.state.settings),
                ),
            ]
        )
        db.commit()
    return seeded_client


def _payment(payment_id: int, status: str) -> dict:
    return {
        "id": payment_id,
        "collector_id": 501,
        "status": status,
        "external_reference": NUMBER,
        "transaction_amount": 50.0,
        "currency_id": "BRL",
    }


def _update_order(client: TestClient, **values: str) -> None:
    with client.app.state.db_manager.session_factory() as db:
        order = db.scalar(select(Order).where(Order.order_number == NUMBER))
        for key, value in values.items():
            setattr(order, key, value)
        db.commit()


def _state(response: httpx.Response) -> str:
    assert response.status_code == 200, response.text
    return response.text.split('data-payment-state="')[1].split('"')[0]


def test_return_after_payment_shows_approved_page_without_webhook(shop: TestClient) -> None:
    shop.app.state.payments = [_payment(11, "approved")]
    response = shop.get(
        "/checkout/mercadopago/retorno",
        params={"order_number": NUMBER, "result": "success", "payment_id": "11", "status": "approved"},
    )
    assert _state(response) == "approved"
    assert "Pagamento aprovado" in response.text
    assert "refresh" not in response.headers


def test_page_finds_payment_even_without_payment_id(shop: TestClient) -> None:
    """Caso relatado: o Mercado Pago mostra erro e o cliente volta sozinho para a loja."""
    shop.app.state.payments = [_payment(12, "rejected"), _payment(11, "approved")]
    assert _state(shop.get(URL)) == "approved"


def test_success_in_url_is_not_proof_of_payment(shop: TestClient) -> None:
    response = shop.get(URL, params={"result": "success"})
    assert _state(response) == "pending"
    assert response.headers["refresh"].endswith("attempt=1")
    last = shop.get(URL, params={"attempt": 24})
    assert "refresh" not in last.headers


def test_abandoned_checkout_with_null_payment_id(shop: TestClient) -> None:
    response = shop.get(
        "/checkout/mercadopago/retorno",
        params={"order_number": NUMBER, "result": "failure", "payment_id": "null"},
    )
    assert _state(response) == "not_completed"


def test_rejected_page_offers_retry_only_to_owner(shop: TestClient) -> None:
    shop.app.state.payments = [_payment(12, "rejected")]
    anonymous = shop.get(URL)
    assert _state(anonymous) == "rejected"
    assert CHECKOUT_URL not in anonymous.text
    assert "50,00" not in anonymous.text

    assert login_customer_with_2fa(shop).status_code == 200
    owner = shop.get(URL)
    assert CHECKOUT_URL in owner.text
    assert "50,00" in owner.text


@pytest.mark.parametrize(
    ("status", "payment_status", "expected"),
    [
        ("cancelled", "failed", "expired"),
        ("cancelled", "paid", "review"),
        ("cancelled", "refunded", "refunded"),
    ],
)
def test_final_states(shop: TestClient, status: str, payment_status: str, expected: str) -> None:
    _update_order(shop, status=status, payment_status=payment_status)
    assert _state(shop.get(URL)) == expected


def test_provider_failure_still_renders_page(shop: TestClient) -> None:
    def offline(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline")

    shop.app.state.mercadopago_http_transport = httpx.MockTransport(offline)
    response = shop.get("/checkout/mercadopago/retorno", params={"order_number": NUMBER, "payment_id": "11"})
    assert _state(response) == "pending"


def test_unknown_order_shows_not_found_page(shop: TestClient) -> None:
    response = shop.get("/checkout/mercadopago/resultado/NAO-EXISTE", headers={"Accept": "text/html"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    ("token", "base", "expected_host", "auto_return"),
    [
        ("APP_USR-teste", "https://loja.example.com", "www.mercadopago.test", True),
        ("APP_USR-teste", "http://192.168.0.10:8000", "www.mercadopago.test", False),
        ("TEST-legado", "http://127.0.0.1:8000", "sandbox.mercadopago.test", False),
    ],
)
def test_checkout_link_and_auto_return(
    shop: TestClient, token: str, base: str, expected_host: str, auto_return: bool
) -> None:
    app: FastAPI = shop.app
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            201,
            json={
                "id": "pref",
                "init_point": "https://www.mercadopago.test/x",
                "sandbox_init_point": "https://sandbox.mercadopago.test/x",
            },
        )

    with app.state.db_manager.session_factory() as db:
        conn = mp.get_active_mp_connection(db)
        conn.access_token_enc = encrypt_secret(token, app.state.settings)
        db.delete(db.scalar(select(PaymentTransaction)))
        db.commit()
        tx = mp.create_mercadopago_preference_for_order(
            db,
            app.state.settings,
            order=db.scalar(select(Order).where(Order.order_number == NUMBER)),
            payer_email="cliente@example.com",
            back_base_url=base,
            notification_url=f"{base}/api/v1/webhooks/mercadopago",
            transport=httpx.MockTransport(handler),
        )
    assert httpx.URL(tx.checkout_url).host == expected_host
    assert ("auto_return" in sent[0]) is auto_return
    # Endereco do Wi-Fi como aviso faz o Mercado Pago recusar a cobranca inteira
    assert ("notification_url" in sent[0]) is auto_return


@pytest.mark.parametrize("url", ["http://10.0.0.5:8000/x", "http://loja.local/x", "http://notebook:8000/x", "http://[::1]/x", "", None])
def test_addresses_the_provider_cannot_reach(url: str | None) -> None:
    assert is_local_url(url)
    assert not is_local_url("https://loja.example.com/x")


def test_public_base_url_requires_https() -> None:
    assert Settings(_env_file=None, public_base_url="").public_base_url is None
    assert Settings(_env_file=None, public_base_url="https://tunel.example.com").public_base_url
    with pytest.raises(ValidationError):
        Settings(_env_file=None, public_base_url="http://tunel.example.com")


def test_open_pages_stop_calling_provider_after_ip_limit(shop: TestClient) -> None:
    """As paginas abrem sem login, entao nao podem servir para disparar consultas sem limite."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(404, json={})

    shop.app.state.mercadopago_http_transport = httpx.MockTransport(handler)
    limiter = SlidingWindowRateLimiter(max_requests_per_minute=3)
    shop.app.state.rate_limiter = limiter
    for payment_id in range(100, 110):
        response = shop.get(
            "/checkout/mercadopago/retorno",
            params={"order_number": NUMBER, "payment_id": str(payment_id)},
            follow_redirects=False,
        )
        assert response.status_code == 303
    assert len(calls) == 3
    assert _state(shop.get(URL)) == "pending"
    assert len(calls) == 3


def test_return_page_ignores_unknown_orders(shop: TestClient) -> None:
    calls: list[str] = []
    shop.app.state.mercadopago_http_transport = httpx.MockTransport(
        lambda request: calls.append(request.url.path) or httpx.Response(404, json={})
    )
    shop.get(
        "/checkout/mercadopago/retorno",
        params={"order_number": "NAO-EXISTE", "payment_id": "11"},
        follow_redirects=False,
    )
    assert calls == []
