"""Testes de catalogo, estoque operacional, carrinho anonimo e checkout simulado."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.seed_fixtures import ADMIN_LOGIN_PAYLOAD, CUSTOMER_LOGIN_PAYLOAD


class TestCatalogAndOperationalInventory:
    """Validate public catalog browsing, search, filtering, and stock lookup."""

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
        assert search_resp.json()["items"][0]["sku"] == "AKI-001"

        # Filter in_stock_only excludes out-of-stock SKU AKI-010
        in_stock_resp = seeded_client.get("/api/v1/products", params={"in_stock_only": True})
        assert in_stock_resp.status_code == 200
        skus = [item["sku"] for item in in_stock_resp.json()["items"]]
        assert "AKI-010" not in skus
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
        by_sku = seeded_client.get("/api/v1/products/AKI-001")
        assert by_sku.status_code == 200
        product = by_sku.json()

        by_id = seeded_client.get(f"/api/v1/products/{product['id']}")
        by_slug = seeded_client.get(f"/api/v1/products/{product['slug']}")
        assert by_id.status_code == 200
        assert by_slug.status_code == 200
        assert by_id.json()["sku"] == by_slug.json()["sku"] == "AKI-001"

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
    """Validate visitor cart operations, stock limits, auth gate on checkout, and stock deduction."""

    def test_visitor_cart_operations_without_authentication(
        self, seeded_client: TestClient
    ) -> None:
        caixa = seeded_client.get("/api/v1/products/AKI-007").json()
        out_of_stock = seeded_client.get("/api/v1/products/AKI-010").json()
        low_stock = seeded_client.get("/api/v1/products/AKI-003").json()

        # Cannot add out-of-stock item
        oos_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": out_of_stock["id"], "quantity": 1},
        )
        assert oos_resp.status_code == 422

        # Cannot exceed available stock (AKI-003 has quantity_available=2)
        over_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": low_stock["id"], "quantity": 5},
        )
        assert over_resp.status_code == 422

        # Add 1x Caixa Organizadora 20L (45.00 < 299.90 => shipping_fee 19.90)
        add_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": caixa["id"], "quantity": 1},
        )
        assert add_resp.status_code == 200
        cart = add_resp.json()
        assert cart["user_id"] is None
        assert cart["total_items"] == 1
        assert cart["subtotal"] == "45.00"
        assert cart["shipping_fee"] == "19.90"
        assert cart["total_amount"] == "64.90"

        # Update to 7x Caixa Organizadora 20L (315.00 >= 299.90 => free shipping 0.00)
        upd_resp = seeded_client.patch(
            f"/api/v1/cart/items/{caixa['id']}",
            json={"quantity": 7},
        )
        assert upd_resp.status_code == 200
        updated = upd_resp.json()
        assert updated["total_items"] == 7
        assert updated["subtotal"] == "315.00"
        assert updated["shipping_fee"] == "0.00"
        assert updated["total_amount"] == "315.00"

        # Remove item
        del_resp = seeded_client.delete(f"/api/v1/cart/items/{caixa['id']}")
        assert del_resp.status_code == 200
        assert del_resp.json()["total_items"] == 0

    def test_checkout_requires_authentication_and_merges_visitor_cart(
        self, seeded_client: TestClient
    ) -> None:
        cafeteira = seeded_client.get("/api/v1/products/AKI-001").json()
        initial_stock = cafeteira["inventory"]["quantity_available"]

        # 1. Anonymous visitor adds 2x Cafeteira
        add_resp = seeded_client.post(
            "/api/v1/cart/items",
            json={"product_id": cafeteira["id"], "quantity": 2},
        )
        assert add_resp.status_code == 200

        # 2. Attempting checkout without login is blocked (401)
        unauth_checkout = seeded_client.post(
            "/api/v1/checkout",
            json={
                "shipping_address": "Av. Paulista, 1000, São Paulo - SP",
                "payment_method": "simulated_pix",
            },
        )
        assert unauth_checkout.status_code == 401

        # 3. Visitor logs in -> anonymous cart merges into customer account
        login_resp = seeded_client.post(
            "/api/v1/auth/login",
            json=CUSTOMER_LOGIN_PAYLOAD,
        )
        assert login_resp.status_code == 200

        # Verify cart still holds the 2 items and is now associated with user
        cart_after_login = seeded_client.get("/api/v1/cart").json()
        assert cart_after_login["total_items"] == 2
        assert cart_after_login["user_id"] == login_resp.json()["user"]["id"]

        # 4. Authenticated checkout succeeds and deducts operational inventory
        checkout_resp = seeded_client.post(
            "/api/v1/checkout",
            json={
                "shipping_address": "Av. Paulista, 1000, Apto 42, São Paulo - SP",
                "payment_method": "simulated_pix",
                "notes": "Entregar em horário comercial",
            },
        )
        assert checkout_resp.status_code == 201
        order = checkout_resp.json()
        assert order["order_number"].startswith("AKI-")
        assert order["status"] == "confirmed"
        assert order["payment_status"] == "simulated_paid"
        assert order["subtotal"] == "93.00"
        assert order["shipping_fee"] == "19.90"
        assert order["total_amount"] == "112.90"
        assert len(order["items"]) == 1
        assert order["items"][0]["quantity"] == 2

        # 5. Operational stock decreased by 2
        updated_inv = seeded_client.get(f"/api/v1/products/{cafeteira['id']}/inventory").json()
        assert updated_inv["quantity_available"] == initial_stock - 2

        # 6. Cart is now fresh & empty
        fresh_cart = seeded_client.get("/api/v1/cart").json()
        assert fresh_cart["total_items"] == 0

        # 7. Order appears in authenticated order history
        orders_resp = seeded_client.get("/api/v1/orders")
        assert orders_resp.status_code == 200
        assert orders_resp.json()["total"] == 1
        assert orders_resp.json()["items"][0]["order_number"] == order["order_number"]

        # 8. Another customer cannot inspect this order (403), while admin can (200)
        seeded_client.post("/api/v1/auth/logout")
        other_reg = seeded_client.post(
            "/api/v1/auth/register",
            json={
                "email": "outro.usuario@example.com",
                "password": "OutraSenha@123",
                "full_name": "Outro Cliente",
            },
        )
        assert other_reg.status_code == 201
        forbidden_resp = seeded_client.get(f"/api/v1/orders/{order['order_number']}")
        assert forbidden_resp.status_code == 403

        admin_login = seeded_client.post(
            "/api/v1/auth/login",
            json=ADMIN_LOGIN_PAYLOAD,
        )
        assert admin_login.status_code == 200
        admin_order_resp = seeded_client.get(f"/api/v1/orders/{order['order_number']}")
        assert admin_order_resp.status_code == 200
        assert admin_order_resp.json()["order_number"] == order["order_number"]
