"""Testes de configuracao, mascara de logs, SQLite, health check e dependencias."""

from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import text

from app.config import Settings
from app.exceptions import ResourceNotFoundError
from app.logging_config import SensitiveDataFilter, redact_sensitive_text
from app.main import create_app
from tests.seed_fixtures import get_configured_or_test_api_key, make_redaction_test_token


class TestHealthEndpoints:
    """Validate health check behavior, headers, and subsystem diagnostics."""

    def test_health_endpoint_returns_healthy(self, client: TestClient) -> None:
        response = client.get("/health")

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "healthy"
        assert payload["app_name"] == "ALPHATRIX AI Commerce"
        assert payload["environment"] == "testing"

        components = payload["components"]
        assert components["database"]["status"] == "healthy"
        assert components["database"]["details"]["dialect"] == "sqlite"
        assert isinstance(components["database"]["details"]["latency_ms"], float)

        assert components["storage"]["status"] == "healthy"
        assert components["storage"]["details"]["directories_writable"] == {
            "documents": True,
            "vector_store": True,
            "uploads": True,
        }

        assert components["ai_configuration"]["status"] == "not_configured"
        assert components["ai_configuration"]["details"]["gemini_api_key_configured"] is False

    def test_versioned_health_endpoint_matches_root_health(self, client: TestClient) -> None:
        response = client.get("/api/v1/health")

        assert response.status_code == 200
        assert response.json()["status"] == "healthy"

    def test_security_and_request_id_headers_are_attached(self, client: TestClient) -> None:
        response = client.get("/health", headers={"X-Request-ID": "req-foundation-001"})

        assert response.status_code == 200
        assert response.headers["X-Request-ID"] == "req-foundation-001"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"

    def test_health_never_exposes_google_api_key(self, tmp_path: Path) -> None:
        secret_key_obj = get_configured_or_test_api_key()
        secret_value = secret_key_obj.get_secret_value()
        data_dir = tmp_path / "data"
        settings = Settings(
            app_env="testing",
            database_url=f"sqlite:///{data_dir / 'secret_check.db'}",
            google_api_key=secret_key_obj,
            data_dir=data_dir,
            documents_dir=data_dir / "documents",
            vector_store_dir=data_dir / "vector_store",
            uploads_dir=data_dir / "uploads",
        )
        app = create_app(settings=settings)

        with TestClient(app) as local_client:
            response = local_client.get("/health")

        assert response.status_code == 200
        assert secret_value not in response.text
        ai_cfg = response.json()["components"]["ai_configuration"]
        assert ai_cfg["status"] == "ready"
        assert ai_cfg["details"]["gemini_api_key_configured"] is True


class TestDatabaseFoundation:
    """Validate SQLite configuration, PRAGMA foreign_keys, and session lifecycle."""

    def test_sqlite_foreign_keys_pragma_enabled(self, test_app: FastAPI) -> None:
        with TestClient(test_app):
            db_manager = test_app.state.db_manager
            with db_manager.engine.connect() as conn:
                fk_enabled = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
        assert fk_enabled == 1

    def test_database_health_check_reports_unhealthy_on_broken_engine(
        self, test_app: FastAPI, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with TestClient(test_app) as local_client:
            monkeypatch.setattr(
                test_app.state.db_manager,
                "check_health",
                lambda: {"healthy": False, "dialect": "sqlite", "latency_ms": 0.1},
            )
            response = local_client.get("/health")

        assert response.status_code == 503
        payload = response.json()
        assert payload["status"] == "unhealthy"
        assert payload["components"]["database"]["status"] == "unhealthy"


class TestConfigurationAndSecurity:
    """Validate Settings cross-field rules, log redaction, and structured error handlers."""

    def test_rag_overlap_must_be_smaller_than_chunk_size(self) -> None:
        with pytest.raises(ValidationError):
            Settings(rag_chunk_size=500, rag_chunk_overlap=500)

    def test_production_rejects_default_secret_key(self) -> None:
        with pytest.raises(ValidationError):
            Settings(
                app_env="production",
                secret_key=SecretStr("change-me-in-production-use-a-long-random-secret"),
            )

    def test_sensitive_data_filter_redacts_secrets(self) -> None:
        fake_key = make_redaction_test_token()
        raw = f"Calling API with {fake_key} and Bearer mysecrettoken123"
        sanitized = redact_sensitive_text(raw)

        assert fake_key not in sanitized
        assert "mysecrettoken123" not in sanitized
        assert "[REDACTED_GOOGLE_API_KEY]" in sanitized
        assert "[REDACTED_TOKEN]" in sanitized

        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="api_key=%s",
            args=("supersecretvalue",),
            exc_info=None,
        )
        log_filter = SensitiveDataFilter()
        assert log_filter.filter(record) is True
        assert "supersecretvalue" not in record.getMessage()

    def test_structured_404_error_envelope(self, client: TestClient) -> None:
        response = client.get("/api/v1/does-not-exist")

        assert response.status_code == 404
        payload = response.json()
        assert payload["error"]["code"] == "HTTP_404"
        assert payload["error"]["request_id"] is not None

    def test_custom_domain_exception_returns_structured_response(self, test_app: FastAPI) -> None:
        @test_app.get("/_test/not-found")
        async def trigger_not_found() -> None:
            raise ResourceNotFoundError("Product SKU-999 not found", details={"sku": "SKU-999"})

        with TestClient(test_app) as local_client:
            response = local_client.get("/_test/not-found")

        assert response.status_code == 404
        payload = response.json()
        assert payload["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert payload["error"]["message"] == "Product SKU-999 not found"
        assert payload["error"]["details"] == {"sku": "SKU-999"}


class TestMandatoryStackCompatibility:
    """Smoke-test that all mandatory libraries import cleanly in the configured environment."""

    @pytest.mark.parametrize(
        "module_name",
        [
            "fastapi",
            "uvicorn",
            "pydantic",
            "pydantic_settings",
            "sqlalchemy",
            "dotenv",
            "jinja2",
            "httpx",
            "langchain",
            "langchain_core",
            "langchain_community",
            "langchain_text_splitters",
            "langgraph",
            "langchain_google_genai",
            "pypdf",
            "faiss",
        ],
    )
    def test_mandatory_dependency_imports(self, module_name: str) -> None:
        imported = importlib.import_module(module_name)
        assert imported is not None
