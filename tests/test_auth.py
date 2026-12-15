"""Testes de hash de senha, sessoes assinadas, autenticacao e permissoes RBAC."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from tests.seed_fixtures import ADMIN_LOGIN_PAYLOAD, CUSTOMER_LOGIN_PAYLOAD, TEST_CUSTOMER_EMAIL
from app.services.security import (
    create_session_token,
    hash_password,
    verify_password,
    verify_session_token,
)


class TestSecurityPrimitives:
    """Validate scrypt hashing and HMAC-SHA256 session token integrity."""

    def test_scrypt_hash_uses_random_salt_and_verifies(self) -> None:
        h1 = hash_password("SenhaForte@2026")
        h2 = hash_password("SenhaForte@2026")

        assert h1 != h2
        assert "SenhaForte@2026" not in h1
        assert verify_password("SenhaForte@2026", h1) is True
        assert verify_password("SenhaErrada@2026", h1) is False

    def test_session_token_rejects_tampering(self, test_settings: Settings) -> None:
        token = create_session_token(user_id=7, role="customer", settings=test_settings)
        payload = verify_session_token(token, test_settings)
        assert payload is not None
        assert payload["sub"] == 7
        assert payload["role"] == "customer"

        tampered = token[:-4] + "XXXX"
        assert verify_session_token(tampered, test_settings) is None


class TestAuthAndAuthorizationEndpoints:
    """Validate register, login, logout, /me, and backend RBAC enforcement."""

    def test_register_login_me_and_logout_flow(self, seeded_client: TestClient) -> None:
        # Register a brand-new customer
        reg_resp = seeded_client.post(
            "/api/v1/auth/register",
            json={
                "email": "novo.cliente@example.com",
                "password": "NovaSenha@123",
                "full_name": "Carlos Pereira",
                "phone": "+55 11 97777-6655",
            },
        )
        assert reg_resp.status_code == 201
        reg_body = reg_resp.json()
        assert reg_body["user"]["email"] == "novo.cliente@example.com"
        assert reg_body["user"]["role"] == "customer"
        assert "password_hash" not in reg_body["user"]

        # Duplicate registration rejected
        dup_resp = seeded_client.post(
            "/api/v1/auth/register",
            json={
                "email": "novo.cliente@example.com",
                "password": "OutraSenha@123",
                "full_name": "Outro Nome",
            },
        )
        assert dup_resp.status_code == 422

        # Authenticated /me via HTTPOnly session cookie
        me_resp = seeded_client.get("/api/v1/auth/me")
        assert me_resp.status_code == 200
        assert me_resp.json()["email"] == "novo.cliente@example.com"

        # Logout clears cookie
        logout_resp = seeded_client.post("/api/v1/auth/logout")
        assert logout_resp.status_code == 200
        assert seeded_client.get("/api/v1/auth/me").status_code == 401

    def test_invalid_credentials_return_401(self, seeded_client: TestClient) -> None:
        resp = seeded_client.post(
            "/api/v1/auth/login",
            json={"email": TEST_CUSTOMER_EMAIL, "password": "wrong-password"},
        )
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "AUTHENTICATION_ERROR"

    def test_backend_rbac_restricts_admin_endpoint(self, seeded_client: TestClient) -> None:
        # Unauthenticated -> 401
        assert seeded_client.get("/api/v1/auth/admin-check").status_code == 401

        # Customer login -> 403 Forbidden
        login_customer = seeded_client.post(
            "/api/v1/auth/login",
            json=CUSTOMER_LOGIN_PAYLOAD,
        )
        assert login_customer.status_code == 200
        assert seeded_client.get("/api/v1/auth/admin-check").status_code == 403

        # Admin login -> 200 OK
        login_admin = seeded_client.post(
            "/api/v1/auth/login",
            json=ADMIN_LOGIN_PAYLOAD,
        )
        assert login_admin.status_code == 200
        admin_check = seeded_client.get("/api/v1/auth/admin-check")
        assert admin_check.status_code == 200
        assert admin_check.json()["role"] == "admin"
