"""A loja nasce vazia, sem dados de exemplo, e a falta de chave da IA aparece com o motivo."""

from __future__ import annotations

import io
from pathlib import Path
import secrets
import struct
from typing import Any
import wave

from fastapi.testclient import TestClient
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatResult
from pydantic import SecretStr
from sqlalchemy import inspect, select, text

from app.config import Settings, _normalize_optional_secret
from app.database.models import Order
from app.main import create_app
from tests.seed_fixtures import (
    FakeRedisLockoutClient,
    TEST_ADMIN_PASSWORD,
    TEST_SETUP_CODE,
    TEST_CUSTOMER_PASSWORD,
    register_customer_with_2fa,
    setup_admin_with_2fa,
)


def _make_clean_settings(
    tmp_path: Path,
    *,
    api_key: str | None = None,
    env: str = "development",
    env_file: Path | None = None,
) -> Settings:
    data_dir = tmp_path / "data"
    kwargs: dict[str, Any] = {
        "_env_file": env_file,
        "app_env": env,
        "debug": True,
        "secret_key": f"test-secret-{secrets.token_hex(24)}",
        "database_url": f"sqlite:///{(data_dir / 'alphatrix.db').resolve()}",
        "redis_url": None,
        "data_dir": data_dir,
        "documents_dir": data_dir / "documents",
        "vector_store_dir": data_dir / "vector_store",
        "uploads_dir": data_dir / "uploads",
        "rate_limit_requests_per_minute": 500,
        "admin_setup_code": TEST_SETUP_CODE if env == "production" else None,
    }
    if env_file is None:
        kwargs["google_api_key"] = SecretStr(api_key) if api_key is not None else None
    return Settings(**kwargs)


def _minimal_png() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def _minimal_wav() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<60h", *([0] * 60)))
    return buf.getvalue()


def _minimal_pdf() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        b"4 0 obj\n<< /Length 44 >>\nstream\nBT /F1 12 Tf 50 750 Td (Produto Teste ALPHATRIX) Tj ET\nendstream\nendobj\n"
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n"
        b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n0000000115 00000 n \n0000000241 00000 n \n0000000334 00000 n \n"
        b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n402\n%%EOF\n"
    )


class _FailingGeminiLlm(BaseChatModel):
    error_message: str = "400 API_KEY_INVALID: API key not valid. Please pass a valid API key."

    @property
    def _llm_type(self) -> str:
        return "failing-gemini-stub"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        raise RuntimeError(self.error_message)


def test_fresh_app_starts_zeroed_even_in_development_and_supports_first_admin_setup(
    tmp_path: Path,
) -> None:
    """Nenhuma tabela pode nascer com dados demo/teste; primeiro acesso cria apenas o admin."""
    settings = _make_clean_settings(tmp_path, api_key=None, env="development")
    app = create_app(settings)

    with TestClient(app) as client:
        dbm = app.state.db_manager
        with dbm.engine.connect() as conn:
            # `alembic_version` guarda a versao do banco, e nao dado da loja
            for table in set(inspect(dbm.engine).get_table_names()) - {"alembic_version"}:
                count = int(conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0)
                assert count == 0, f"Tabela '{table}' iniciou com {count} registros inesperados"

        home = client.get("/")
        assert home.status_code == 200
        assert "Cafeteira Italiana 3 Xícaras" not in home.text

        login_page = client.get("/admin/login")
        assert login_page.status_code == 200
        assert 'data-start="register" data-setup="1"' in login_page.text

        setup_ok, setup_verify = setup_admin_with_2fa(
            client,
            {
                "full_name": "Administrador Inicial",
                "email": "dono-test@alphatrix.local",
                "password": TEST_ADMIN_PASSWORD,
            },
        )
        assert setup_ok.status_code == 201
        assert setup_ok.json()["user"]["role"] == "admin"
        assert setup_ok.json()["requires_2fa"] is True
        assert setup_ok.json()["enrollment_required"] is True
        assert setup_verify.status_code == 200

        # Segunda tentativa deve ser bloqueada permanentemente (403)
        setup_again = client.post(
            "/api/v1/auth/setup-admin",
            json={
                "full_name": "Invasor",
                "email": "invasor-test@alphatrix.local",
                "password": TEST_ADMIN_PASSWORD,
            },
        )
        assert setup_again.status_code == 403

        analytics = client.get("/api/v1/admin/analytics?period=7d&channel=all")
        assert analytics.status_code == 200
        data = analytics.json()
        assert data["kpis"]["revenue"] == 0.0
        assert data["kpis"]["orders"] == 0
        assert data["kpis"]["customers"] == 0
        assert data["top_products"] == []
        assert data["categories"] == []
        assert data["recent_orders"] == []
        assert all(v == 0 for v in data["live_counts"].values())


def test_missing_or_placeholder_api_key_raises_explicit_error_in_chat_rag_and_multimodal(
    tmp_path: Path,
) -> None:
    """Sem GOOGLE_API_KEY valida, chat, RAG e multimodal retornam Erro de API KEY (nunca fallback)."""
    for idx, raw_key in enumerate((None, "", "sua_chave_aqui", "your_api_key_here", '""')):
        sub_dir = tmp_path / f"case_{idx}"
        settings = _make_clean_settings(sub_dir, api_key=raw_key, env="production")
        assert settings.is_gemini_configured is False

        app = create_app(settings)
        app.state.redis_client = FakeRedisLockoutClient()
        with TestClient(app) as client:
            setup_res, verify_res = setup_admin_with_2fa(
                client,
                {
                    "full_name": "Admin",
                    "email": "admin-clean@alphatrix.local",
                    "password": TEST_ADMIN_PASSWORD,
                },
            )
            assert setup_res.status_code == 201
            assert verify_res.status_code == 200
            admin_headers = {"Authorization": f"Bearer {verify_res.json()['access_token']}"}

            chat_resp = client.post(
                "/api/v1/chat/message",
                json={"message": "Oi, bom dia! Vocês têm cafeteira?"},
            )
            assert chat_resp.status_code == 500
            chat_err = chat_resp.json()["error"]
            assert chat_err["code"] == "CONFIGURATION_ERROR"
            assert "Erro de API KEY" in chat_err["message"]
            assert "GOOGLE_API_KEY" in chat_err["message"]

            rag_query = client.post(
                "/api/v1/admin/rag/query",
                json={"question": "Quais produtos existem?"},
                headers=admin_headers,
            )
            assert rag_query.status_code == 500
            assert "Erro de API KEY" in rag_query.json()["error"]["message"]

            rag_search = client.post(
                "/api/v1/admin/rag/search",
                json={"query": "cafeteira"},
                headers=admin_headers,
            )
            assert rag_search.status_code == 500
            assert "Erro de API KEY" in rag_search.json()["error"]["message"]

            upload_resp = client.post(
                "/api/v1/admin/documents/upload",
                files={"file": ("catalogo.pdf", _minimal_pdf(), "application/pdf")},
                data={"category": "catalogo", "auto_index": "true"},
                headers=admin_headers,
            )
            assert upload_resp.status_code == 500
            assert "Erro de API KEY" in upload_resp.json()["error"]["message"]
            assert (
                client.get("/api/v1/admin/documents", headers=admin_headers).json()["items"]
                == []
            )

            img_resp = client.post(
                "/api/v1/chat/image",
                files={"file": ("foto.png", _minimal_png(), "image/png")},
                data={"caption": "cafeteira"},
            )
            assert img_resp.status_code == 500
            assert "Erro de API KEY" in img_resp.json()["error"]["message"]

            aud_resp = client.post(
                "/api/v1/chat/audio",
                files={"file": ("voz.wav", _minimal_wav(), "audio/wav")},
            )
            assert aud_resp.status_code == 500
            assert "Erro de API KEY" in aud_resp.json()["error"]["message"]


def test_rejected_or_quota_limited_gemini_key_surfaces_error_instead_of_generic_chat(
    tmp_path: Path, monkeypatch
) -> None:
    """Chave lida do .env mas recusada ou com 429 nunca cai em resposta generica."""
    dotenv_path = tmp_path / ".env"
    dotenv_token = f"dotenv-rejected-{secrets.token_hex(12)}"
    dotenv_path.write_text(f'GOOGLE_API_KEY="{dotenv_token}"\n', encoding="utf-8")

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    settings = _make_clean_settings(tmp_path, env="development", env_file=dotenv_path)
    assert settings.is_gemini_configured is True
    assert settings.google_api_key is not None
    assert settings.google_api_key.get_secret_value() == dotenv_token

    app = create_app(settings)

    monkeypatch.setattr(
        "app.agents.chat_service.get_chat_model",
        lambda *_args, **_kwargs: _FailingGeminiLlm(
            error_message="400 API_KEY_INVALID: API key not valid."
        ),
    )

    with TestClient(app) as client:
        resp = client.post("/api/v1/chat/message", json={"message": "Quero ver ofertas"})
        assert resp.status_code == 500
        err = resp.json()["error"]
        assert err["code"] == "CONFIGURATION_ERROR"
        assert "Erro de API KEY" in err["message"]

        monkeypatch.setattr(
            "app.agents.chat_service.get_chat_model",
            lambda *_args, **_kwargs: _FailingGeminiLlm(
                error_message="429 RESOURCE_EXHAUSTED: quota exceeded"
            ),
        )
        quota_resp = client.post("/api/v1/chat/message", json={"message": "Quero ver ofertas"})
        assert quota_resp.status_code == 502
        q_err = quota_resp.json()["error"]
        assert q_err["code"] == "EXTERNAL_SERVICE_ERROR"
        assert "429" in q_err["message"]


def test_real_order_updates_analytics_without_demo_baseline(tmp_path: Path) -> None:
    """Pedidos reais populam o dashboard sem inflar com metricas ficticias."""
    from decimal import Decimal
    from app.database.models import Category, Inventory, Product

    settings = _make_clean_settings(tmp_path, api_key=None, env="production")
    app = create_app(settings)
    app.state.redis_client = FakeRedisLockoutClient()

    with TestClient(app) as client:
        setup_res, verify_res = setup_admin_with_2fa(
            client,
            {
                "full_name": "Admin Real",
                "email": "adminreal@alphatrix.local",
                "password": TEST_ADMIN_PASSWORD,
            },
        )
        assert setup_res.status_code == 201
        assert verify_res.status_code == 200
        admin_headers = {"Authorization": f"Bearer {verify_res.json()['access_token']}"}
        with app.state.db_manager.session_factory() as db:
            cat = Category(name="Casa", slug="casa", description="Casa")
            db.add(cat)
            db.flush()
            prod = Product(
                sku="REAL-001",
                name="Produto Real Teste",
                slug="produto-real-teste",
                description="Produto real cadastrado para testes de analytics.",
                category_id=cat.id,
                price=Decimal("100.00"),
                is_active=True,
                is_featured=True,
            )
            db.add(prod)
            db.flush()
            db.add(Inventory(product_id=prod.id, quantity_available=10, quantity_reserved=0))
            db.commit()
            prod_id = prod.id

        # Outro cliente compra de verdade
        client2 = TestClient(app)
        reg, reg_verify = register_customer_with_2fa(
            client2,
            {
                "full_name": "Cliente Real",
                "email": "clientereal@alphatrix.local",
                "password": TEST_CUSTOMER_PASSWORD,
            },
        )
        assert reg.status_code == 201
        assert reg_verify.status_code == 200
        cust_headers = {"Authorization": f"Bearer {client2.cookies['alphatrix_session']}"}
        add_res = client2.post(
            "/api/v1/cart/items",
            json={"product_id": prod_id, "quantity": 2},
            headers=cust_headers,
        )
        assert add_res.status_code == 200
        chk = client2.post(
            "/api/v1/checkout",
            json={
                "fulfillment_mode": "store_pickup",
                "customer_name": "Cliente Real",
                "customer_phone": "11999998888",
                "payment_method": "pickup_pix",
            },
            headers=cust_headers,
        )
        assert chk.status_code == 201
        expected_total = float(chk.json()["total_amount"])

        # Pagar na retirada so vira venda quando o cliente leva, como no relatorio
        waiting = client.get("/api/v1/admin/analytics?period=7d&channel=all", headers=admin_headers).json()
        assert waiting["kpis"]["orders"] == 0 and waiting["kpis"]["revenue"] == 0
        with client.app.state.db_manager.session_factory() as db:
            db.scalar(select(Order).where(Order.order_number == chk.json()["order_number"])).status = "delivered"
            db.commit()

        analytics = client.get(
            "/api/v1/admin/analytics?period=7d&channel=all",
            headers=admin_headers,
        )
        assert analytics.status_code == 200
        data = analytics.json()
        assert data["kpis"]["orders"] == 1
        assert data["kpis"]["revenue"] == expected_total
        assert len(data["top_products"]) == 1
        assert data["top_products"][0]["sku"] == "REAL-001"
        assert data["top_products"][0]["units_sold"] == 2
        assert len(data["recent_orders"]) == 1
        assert data["recent_orders"][0]["customer_name"] == "Cliente Real"


def test_placeholder_helper_normalizes_quotes_and_rejects_dummies(tmp_path: Path, monkeypatch) -> None:
    """Garante leitura real de arquivo .env, limpeza de aspas e rejeicao de placeholders."""
    assert _normalize_optional_secret(None) is None
    assert _normalize_optional_secret("   ") is None
    assert _normalize_optional_secret('""') is None
    assert _normalize_optional_secret("sua_chave_aqui") is None
    assert _normalize_optional_secret("<api_key>") is None

    sample_token = f"sample-dotenv-token-{secrets.token_hex(8)}"
    assert _normalize_optional_secret(f'  "{sample_token}"  ') == sample_token

    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text(f'GOOGLE_API_KEY="{sample_token}"\n', encoding="utf-8")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    loaded = Settings(
        _env_file=dotenv_path,
        app_env="testing",
        secret_key=SecretStr(f"test-secret-{secrets.token_hex(24)}"),
    )
    assert loaded.is_gemini_configured is True
    assert loaded.google_api_key is not None
    assert loaded.google_api_key.get_secret_value() == sample_token

