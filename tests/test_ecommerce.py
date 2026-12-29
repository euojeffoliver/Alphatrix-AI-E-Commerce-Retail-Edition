"""Testes de catalogo, estoque operacional, carrinho anonimo e checkout simulado."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.seed_fixtures import (
    login_admin_with_2fa,
    login_customer_with_2fa,
    register_customer_with_2fa,
)


class TestCatalogAndOperationalInventory:
    def test_list_categories_and_products(self, seeded_client: TestClient) -> None:
        cat_resp = seeded_client.get("/api/v1/categories")
        assert cat_resp.status_code == 200
        categories = cat_resp.json()
        assert len(categories) == 5

        prod_resp = seeded_client.get("/api/v1/products")
        assert prod_resp.status_code == 200
        payload = prod_resp.json()
        assert payload["total"] == 10
        assert len(payload["items"]) == 10

    def test_search_and_filter_products(self, seeded_client: TestClient) -> None:
        # Text search
        search_resp = seeded_client.get("/api/v1/products", params={"q": "Cafeteira"})
        assert search_resp.status_code == 200
        assert search_resp.json()["total"] == 1
        assert search_resp.json()["items"][0]["sku"] == "AX-001"

        # Filter in_stock_only excludes out-of-stock SKU AX-010
        in_stock_resp = seeded_client.get("/api/v1/products", params={"in_stock_only": True})
        assert in_stock_resp.status_code == 200
        skus = [item["sku"] for item in in_stock_resp.json()["items"]]
        assert "AX-010" not in skus
        assert len(skus) == 9

        # Category filter + price range
        cat_filter = seeded_client.get(
            "/api/v1/products",
            params={"category": "cozinha-cafe", "max_price": "60.00"},
        )
        assert cat_filter.status_code == 200
        assert cat_filter.json()["total"] == 2

    def test_product_detail_by_id_slug_and_sku_plus_inventory(
        self, seeded_client: TestClient
    ) -> None:
        by_sku = seeded_client.get("/api/v1/products/AX-001")
        assert by_sku.status_code == 200
        product = by_sku.json()

        by_id = seeded_client.get(f"/api/v1/products/{product['id']}")
        by_slug = seeded_client.get(f"/api/v1/products/{product['slug']}")
        assert by_id.status_code == 200
        assert by_slug.status_code == 200
        assert by_id.json()["sku"] == by_slug.json()["sku"] == "AX-001"

        inv_resp = seeded_client.get(f"/api/v1/products/{product['id']}/inventory")
        assert inv_resp.status_code == 200
        assert inv_resp.json()["quantity_available"] == 4
        assert inv_resp.json()["is_in_stock"] is True

    def test_sql_injection_payload_in_search_is_harmless(self, seeded_client: TestClient) -> None:
        resp = seeded_client.get(
            "/api/v1/products",
            params={"q": "' OR '1'='1'; DROP TABLE products; --"},
        )
        assert resp.status_code == 200
        assert resp.json()["total"] == 0
        # Table remains completely intact
        assert seeded_client.get("/api/v1/products").json()["total"] == 10


class TestAnonymousCartAndAuthenticatedCheckout:
    """Visitante monta o carrinho; para comprar, precisa entrar."""

    def test_visitor_cart_operations_without_authentication(
        self, seeded_client: TestClient
    ) -> None:
        caixa = seeded_client.get("/api/v1/products/AX-007").json()
        out_of_stock = seeded_client.get("/api/v1/products/AX-010").json()
        low_stock = seeded_client.get("/api/v1/products/AX-003").json()

        # Cannot add out-of-stock item
        oos_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": out_of_stock["id"], "quantity": 1},
        )
        assert oos_resp.status_code == 422

        # Cannot exceed available stock (AX-003 has quantity_available=2)
        over_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": low_stock["id"], "quantity": 5},
        )
        assert over_resp.status_code == 422

        # Add 1x Caixa Organizadora 20L (47.90 < 299.90 => shipping_fee 19.90)
        add_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": caixa["id"], "quantity": 1},
        )
        assert add_resp.status_code == 200
        cart = add_resp.json()
        assert cart["user_id"] is None
        assert cart["total_items"] == 1
        assert cart["subtotal"] == "47.90"
        assert cart["shipping_fee"] == "19.90"
        assert cart["total_amount"] == "67.80"

        # Update to 7x Caixa Organizadora 20L (335.30 >= 299.90 => free shipping 0.00)
        upd_resp = seeded_client.patch(
            f"/api/v1/cart/items/{caixa['id']}",
            json={"quantity": 7},
        )
        assert upd_resp.status_code == 200
        updated = upd_resp.json()
        assert updated["total_items"] == 7
        assert updated["subtotal"] == "335.30"
        assert updated["shipping_fee"] == "0.00"
        assert updated["total_amount"] == "335.30"

        # Remove item
        del_resp = seeded_client.delete(f"/api/v1/cart/items/{caixa['id']}")
        assert del_resp.status_code == 200
        assert del_resp.json()["total_items"] == 0

    def test_checkout_requires_authentication_and_merges_visitor_cart(
        self, seeded_client: TestClient
    ) -> None:
        cafeteira = seeded_client.get("/api/v1/products/AX-001").json()
        initial_stock = cafeteira["inventory"]["quantity_available"]

        # Anonymous visitor adds 2x Cafeteira
        add_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": cafeteira["id"], "quantity": 2},
        )
        assert add_resp.status_code == 200

        # Sem entrar na conta, a compra e recusada
        unauth_checkout = seeded_client.post(
            "/api/v1/checkout",
            json={
                "shipping_address": "Av. Paulista, 1000, São Paulo - SP",
                "payment_method": "simulated_pix",
            },
        )
        assert unauth_checkout.status_code == 401

        # Visitor logs in -> anonymous cart merges into customer account
        login_resp = login_customer_with_2fa(seeded_client)
        assert login_resp.status_code == 200

        # Depois de entrar, os 2 itens continuam no carrinho
        cart_after_login = seeded_client.get("/api/v1/cart").json()
        assert cart_after_login["total_items"] == 2
        assert cart_after_login["user_id"] == login_resp.json()["user"]["id"]

        # Com a conta aberta, a compra passa e baixa o estoque
        checkout_resp = seeded_client.post(
            "/api/v1/checkout",
            json={
                "shipping_address": "Av. Paulista, 1000, Apto 42, São Paulo - SP",
                "payment_method": "simulated_pix",
                "delivery_tip": "business",
            },
        )
        assert checkout_resp.status_code == 201
        order = checkout_resp.json()
        assert order["order_number"].startswith("AX-")
        assert order["status"] == "confirmed"
        assert order["payment_status"] == "simulated_paid"
        assert order["subtotal"] == "97.80"
        assert order["shipping_fee"] == "19.90"
        assert order["total_amount"] == "117.70"
        assert len(order["items"]) == 1
        assert order["items"][0]["quantity"] == 2

        # Operational stock decreased by 2
        updated_inv = seeded_client.get(f"/api/v1/products/{cafeteira['id']}/inventory").json()
        assert updated_inv["quantity_available"] == initial_stock - 2

        # O carrinho fica vazio
        fresh_cart = seeded_client.get("/api/v1/cart").json()
        assert fresh_cart["total_items"] == 0

        # Order appears in authenticated order history
        orders_resp = seeded_client.get("/api/v1/orders")
        assert orders_resp.status_code == 200
        assert orders_resp.json()["total"] == 1
        assert orders_resp.json()["items"][0]["order_number"] == order["order_number"]

        # Another customer cannot inspect this order (403), while admin can (200)
        seeded_client.post("/api/v1/auth/logout")
        other_reg, other_verify = register_customer_with_2fa(
            seeded_client,
            {
                "email": "outro.usuario@example.com",
                "password": "Cafezal@123",
                "full_name": "Outro Cliente",
            },
        )
        assert other_reg.status_code == 201
        assert other_verify.status_code == 200
        forbidden_resp = seeded_client.get(f"/api/v1/orders/{order['order_number']}")
        assert forbidden_resp.status_code == 403

        admin_login = login_admin_with_2fa(seeded_client)
        assert admin_login.status_code == 200
        admin_order_resp = seeded_client.get(f"/api/v1/orders/{order['order_number']}")
        assert admin_order_resp.status_code == 200
        assert admin_order_resp.json()["order_number"] == order["order_number"]
