"""Testes de interface web: loja publica, widget de chat, assets estaticos e painel admin."""

from __future__ import annotations

from fastapi.testclient import TestClient

from tests.seed_fixtures import login_admin_with_2fa, login_customer_with_2fa


class TestPublicStorefrontAndWhatsAppUI:
    """Validate server-rendered storefront pages, filters, and WhatsApp assistant markup."""

    def test_home_renders_catalog_and_whatsapp_widget(self, seeded_client: TestClient) -> None:
        resp = seeded_client.get("/")
        assert resp.status_code == 200
        html = resp.text

        assert "ALPHATRIX" in html
        assert "Cafeteira Italiana 3 Xícaras" in html
        assert "Atendimento ALPHATRIX" in html
        assert 'id="catalog-end-chat-cta"' in html
        assert "Não encontrou seu produto, fale com o" in html
        assert "consultar o estoque completo." in html
        assert 'id="wa-drawer"' in html
        assert 'id="wa-image-input"' in html
        assert 'id="wa-audio-input"' in html
        # Public storefront should remain friendly and clean (no AI/RAG jargon, no marquee news bar, no admin link)
        assert "LangGraph" not in html
        assert "FAISS" not in html
        assert "Assistente Multimodal" not in html
        assert "promo-marquee" not in html
        assert "/admin" not in html

        # Category and search filters work cleanly
        filtered = seeded_client.get("/?category=cozinha-cafe&q=Cafeteira")
        assert filtered.status_code == 200
        assert "Cafeteira Italiana 3 Xícaras" in filtered.text

    def test_product_detail_cart_login_and_checkout_pages(
        self, seeded_client: TestClient
    ) -> None:
        detail = seeded_client.get("/produto/cafeteira-italiana-3-xicaras")
        assert detail.status_code == 200
        assert "AKI-001" in detail.text
        assert "Alumínio polido" in detail.text

        assert seeded_client.get("/produto/inexistente").status_code == 404
        assert seeded_client.get("/carrinho").status_code == 200

        # Open redirect protection on /login?next= and clean login-only initial card
        login_page = seeded_client.get("/login?next=//evil.example.com")
        assert login_page.status_code == 200
        assert 'data-next="/"' in login_page.text
        assert "Cliente demo" not in login_page.text
        assert 'id="show-register-btn"' in login_page.text
        assert 'id="register-view" hidden' in login_page.text

        # Checkout prompts login when visitor is unauthenticated
        unauth_checkout = seeded_client.get("/checkout")
        assert unauth_checkout.status_code == 200
        assert "Entrar ou Criar Conta para Finalizar" in unauth_checkout.text

        # Orders redirects unauthenticated user to /login
        unauth_orders = seeded_client.get("/pedidos", follow_redirects=False)
        assert unauth_orders.status_code == 303
        assert "/login" in unauth_orders.headers["location"]

        # After customer login, checkout & orders render full customer views
        assert login_customer_with_2fa(seeded_client).status_code == 200
        auth_checkout = seeded_client.get("/checkout")
        assert auth_checkout.status_code == 200
        assert 'id="checkout-form"' in auth_checkout.text
        assert "Em desenvolvimento" in auth_checkout.text
        assert "Retirada na Loja — Enviar para Vendas" in auth_checkout.text
        assert 'id="customer_phone"' in auth_checkout.text
        assert "pickup_pix" in auth_checkout.text
        assert "demonstração" not in auth_checkout.text.lower()
        assert seeded_client.get("/pedidos").status_code == 200

    def test_static_css_js_and_svg_assets_served(self, seeded_client: TestClient) -> None:
        for asset in (
            "/static/css/styles.css",
            "/static/css/admin.css",
            "/static/js/store.js",
            "/static/js/whatsapp_chat.js",
            "/static/js/admin.js",
            "/static/images/favicon.svg",
            "/static/images/products/cafeteira-italiana-3-xicaras.png",
            "/static/images/products/chaleira-eletrica-2l-127v.png",
            "/static/images/products/garrafa-termica-roma-preta-1l-unitermi.png",
            "/static/images/products/fone-de-ouvido-sem-fio.png",
        ):
            resp = seeded_client.get(asset)
            assert resp.status_code == 200, f"Static asset failed: {asset}"

        # Mic buttons (chat + admin produto) must activate real device microphone (MediaRecorder), never open a file picker
        wa_js = seeded_client.get("/static/js/whatsapp_chat.js").text
        assert "navigator.mediaDevices.getUserMedia" in wa_js
        assert "MediaRecorder" in wa_js
        assert "audioInput?.click()" not in wa_js
        assert "audioInput.click()" not in wa_js

        adm_js = seeded_client.get("/static/js/admin.js").text
        assert "navigator.mediaDevices.getUserMedia" in adm_js
        assert "MediaRecorder" in adm_js
        assert "/api/v1/admin/website/products/transcribe-description" in adm_js


class TestIndependentPrivateAdminPanel:
    """Verify backend-enforced RBAC for /admin and /admin/login."""

    def test_admin_panel_requires_authenticated_admin_role(
        self, seeded_client: TestClient
    ) -> None:
        # 1. Admin login page is accessible and independent of public store
        login_page = seeded_client.get("/admin/login")
        assert login_page.status_code == 200
        assert "Painel Admin" in login_page.text
        assert 'id="wa-drawer"' not in login_page.text

        # 2. Unauthenticated access to /admin redirects to /admin/login
        unauth = seeded_client.get("/admin", follow_redirects=False)
        assert unauth.status_code == 303
        assert unauth.headers["location"] == "/admin/login"

        # 3. Authenticated customer gets HTTP 403 Forbidden (backend RBAC)
        assert login_customer_with_2fa(seeded_client).status_code == 200
        customer_attempt = seeded_client.get("/admin", follow_redirects=False)
        assert customer_attempt.status_code == 403

        # 4. Authenticated admin accesses reorganized Dashboard, Produtos, Gestao de Estoque & Website modules
        assert login_admin_with_2fa(seeded_client).status_code == 200
        admin_page = seeded_client.get("/admin")
        assert admin_page.status_code == 200
        assert "Dashboard Comercial" in admin_page.text
        assert 'id="tab-panel-dashboard"' in admin_page.text
        assert 'id="tab-panel-products"' in admin_page.text
        assert 'id="tab-panel-vectors"' in admin_page.text
        assert 'id="tab-panel-website"' in admin_page.text
        assert 'data-tab-panel="vectors" hidden' in admin_page.text
        assert admin_page.text.find('id="wm-prod-image"') < admin_page.text.find('id="wm-prod-name"')
        assert 'id="wm-desc-mic-btn"' in admin_page.text
        assert "Gestão de Estoque" in admin_page.text
        assert "Base Vetorial" not in admin_page.text
        assert "Vetores no Índice" not in admin_page.text
        assert 'id="pdf-upload-form"' in admin_page.text
        assert 'id="rag-test-form"' in admin_page.text
        assert 'id="handoffs-tbody"' in admin_page.text

        # 5. Interactive admin analytics endpoint enforces RBAC & reflects only real DB sales
        analytics = seeded_client.get("/api/v1/admin/analytics?period=30d&channel=whatsapp")
        assert analytics.status_code == 200
        payload = analytics.json()
        assert payload["period"] == "30d"
        assert payload["channel"] == "whatsapp"
        assert len(payload["series"]) >= 4
        assert payload["top_products"] == []
        assert payload["kpis"]["revenue"] == 0.0
        assert len(payload["channels"]) == 2
