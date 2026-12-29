"""Testes para geracao sequencial de SKU e paginas de aviso HTML sem codigo de erro."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agents.chat_service import ChatService
from app.config import Settings
from app.exceptions import AuthenticationError, AuthorizationError
from app.main import create_app
from tests.seed_fixtures import login_admin_with_2fa, seed_database


def _make_app(tmp_path: Path) -> FastAPI:
    data_dir = tmp_path / "sku_err_data"
    settings = Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        database_url=f"sqlite:///{data_dir / 'app.db'}",
        redis_url=None,
        google_api_key=None,
        rate_limit_requests_per_minute=500,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
    )
    app = create_app(settings=settings)
    app.state.chat_service = ChatService(
        settings=app.state.settings,
        rag_service=app.state.rag_service,
        use_configured_llm=False,
    )
    return app


def _extract_main_text(html: str) -> str:
    main_match = re.search(r"<main[^>]*>(.*?)</main>", html, flags=re.IGNORECASE | re.DOTALL)
    chunk = main_match.group(1) if main_match else html
    text = re.sub(r"<style[^>]*>.*?</style>", " ", chunk, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def test_next_sku_sequential_generation_and_admin_button(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        assert login_admin_with_2fa(client).status_code == 200

        # Apos os 10 produtos seed (AX-001..AX-010), proximo e AX-011
        r1 = client.get("/api/v1/admin/website/products/next-sku")
        assert r1.status_code == 200, r1.text
        data1 = r1.json()
        assert data1["sku"] == "AX-011"
        assert data1["based_on"] == "AX-010"

        # Cadastra AX-015 -> proximo deve ser AX-016
        cats = client.get("/api/v1/admin/website/categories").json()["items"]
        cat_id = cats[0]["id"]
        c15 = client.post(
            "/api/v1/admin/website/products",
            json={
                "name": "Produto Teste 15",
                "sku": "AX-015",
                "category_id": cat_id,
                "price": 19.9,
                "description": "Descricao teste 15",
                "quantity_available": 2,
                "publish_immediately": False,
            },
        )
        assert c15.status_code == 201, c15.text

        r2 = client.get("/api/v1/admin/website/products/next-sku")
        assert r2.status_code == 200
        assert r2.json()["sku"] == "AX-016"
        assert r2.json()["based_on"] == "AX-015"

        # Prefixo customizado
        rp1 = client.get("/api/v1/admin/website/products/next-sku?prefix=CAF-")
        assert rp1.status_code == 200
        assert rp1.json()["sku"] == "CAF-001"

        # Botao aparece ao lado do campo SKU no /admin
        admin_html = client.get("/admin").text
        assert 'id="wm-prod-sku-random-btn"' in admin_html


def test_html_error_pages_hide_status_codes_while_api_stays_json(tmp_path: Path) -> None:
    app = _make_app(tmp_path)

    @app.get("/_test/deny-auth")
    def _deny_auth() -> None:
        raise AuthenticationError("Token ausente")

    @app.get("/_test/deny-forbidden")
    def _deny_forbidden() -> None:
        raise AuthorizationError("Sem permissao")

    with TestClient(app) as client:
        with app.state.db_manager.session_factory() as db:
            seed_database(db, settings=app.state.settings)

        # 1) Pagina inexistente -> HTML amigavel sem "404"
        r404 = client.get("/endereco-que-nao-existe", headers={"Accept": "text/html"})
        assert r404.status_code == 404
        assert "text/html" in r404.headers["content-type"]
        body404 = _extract_main_text(r404.text)
        assert "Página não encontrada" in body404
        assert "404" not in body404

        # 2) Produto inexistente -> HTML amigavel sem "404"
        rprod = client.get("/produtos/nao-existe-aqui", headers={"Accept": "text/html"})
        assert rprod.status_code == 404
        assert "text/html" in rprod.headers["content-type"]
        body_prod = _extract_main_text(rprod.text)
        assert "Página não encontrada" in body_prod
        assert "404" not in body_prod

        # 3) 401 -> HTML amigavel sem "401"
        r401 = client.get("/_test/deny-auth", headers={"Accept": "text/html"})
        assert r401.status_code == 401
        assert "text/html" in r401.headers["content-type"]
        body401 = _extract_main_text(r401.text)
        assert "Autenticação necessária" in body401
        assert "401" not in body401

        # 4) 403 -> HTML amigavel sem "403"
        r403 = client.get("/_test/deny-forbidden", headers={"Accept": "text/html"})
        assert r403.status_code == 403
        assert "text/html" in r403.headers["content-type"]
        body403 = _extract_main_text(r403.text)
        assert "Acesso não permitido" in body403
        assert "403" not in body403

        # 5) Rota /api/ continua retornando JSON estruturado
        rapi = client.get("/api/v1/nao-existe")
        assert rapi.status_code == 404
        assert "application/json" in rapi.headers["content-type"]
        assert rapi.json()["error"]["code"] == "HTTP_404"
