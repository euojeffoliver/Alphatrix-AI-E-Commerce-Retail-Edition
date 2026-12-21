"""Shared Pytest fixtures for isolated, repeatable ALPHATRIX AI Commerce tests."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.seed_fixtures import seed_database


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    """Create isolated test settings backed by temporary storage and SQLite DB."""
    data_dir = tmp_path / "data"
    return Settings(
        app_env="testing",
        debug=True,
        log_level="INFO",
        database_url=f"sqlite:///{data_dir / 'test_alphatrix.db'}",
        google_api_key=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
    )


@pytest.fixture()
def test_app(test_settings: Settings) -> FastAPI:
    """Create a FastAPI app instance bound to isolated test settings."""
    return create_app(settings=test_settings)


@pytest.fixture()
def client(test_app: FastAPI) -> Iterator[TestClient]:
    """Yield an HTTPX-backed FastAPI TestClient with lifespan hooks executed."""
    with TestClient(test_app) as test_client:
        yield test_client


@pytest.fixture()
def seeded_client(test_app: FastAPI) -> Iterator[TestClient]:
    """Yield a TestClient whose isolated SQLite DB is populated with demo seed data."""
    with TestClient(test_app) as test_client:
        with test_app.state.db_manager.session_factory() as session:
            seed_database(session)
        yield test_client
