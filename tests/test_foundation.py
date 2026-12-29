"""A base do sistema: migracoes, Redis, arquivos, permissoes, auditoria e dados da loja."""

from __future__ import annotations

import io
import secrets
import time
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from sqlalchemy import inspect

from app.agents.session_memory import RedisSessionMemoryStore
from app.config import Settings
from app.core.audit import redact_audit_payload
from app.core.storage.base import normalize_storage_key
from app.core.storage.local import LocalObjectStorage
from app.core.storage.s3 import S3ObjectStorage
from app.database.base import Base
from app.database.session import create_database_manager
from app.exceptions import ResourceNotFoundError
from app.services.rate_limiter import RedisSlidingWindowRateLimiter
from tests.seed_fixtures import (
    TEST_ADMIN_PASSWORD,
    login_admin_with_2fa,
    login_customer_with_2fa,
    setup_admin_with_2fa,
)


class _FakeRedisPipeline:
    def __init__(self, store: "_FakeRedisClient") -> None:
        self._store = store
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    def zremrangebyscore(self, key: str, min_score: Any, max_score: Any) -> "_FakeRedisPipeline":
        self._ops.append(("zremrangebyscore", (key, min_score, max_score)))
        return self

    def zcard(self, key: str) -> "_FakeRedisPipeline":
        self._ops.append(("zcard", (key,)))
        return self

    def zrange(self, key: str, start: int, end: int, withscores: bool = False) -> "_FakeRedisPipeline":
        self._ops.append(("zrange", (key, start, end, withscores)))
        return self

    def zadd(self, key: str, mapping: dict[str, float]) -> "_FakeRedisPipeline":
        self._ops.append(("zadd", (key, mapping)))
        return self

    def expire(self, key: str, seconds: int) -> "_FakeRedisPipeline":
        self._ops.append(("expire", (key, seconds)))
        return self

    def execute(self) -> list[Any]:
        results: list[Any] = []
        for op, args in self._ops:
            if op == "zremrangebyscore":
                key, _min_s, max_s = args
                zset = self._store.zsets.get(key, {})
                to_del = [m for m, sc in zset.items() if sc <= float(max_s)]
                for m in to_del:
                    del zset[m]
                results.append(len(to_del))
            elif op == "zcard":
                (key,) = args
                results.append(len(self._store.zsets.get(key, {})))
            elif op == "zrange":
                key, start, end, withscores = args
                items = sorted(self._store.zsets.get(key, {}).items(), key=lambda kv: kv[1])
                sliced = items[start : (None if end == -1 else end + 1)]
                results.append(sliced if withscores else [m for m, _ in sliced])
            elif op == "zadd":
                key, mapping = args
                zset = self._store.zsets.setdefault(key, {})
                zset.update({str(k): float(v) for k, v in mapping.items()})
                results.append(len(mapping))
            elif op == "expire":
                key, seconds = args
                self._store.expiries[key] = time.time() + int(seconds)
                results.append(True)
        self._ops.clear()
        return results


class _FakeRedisClient:
    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.kv: dict[str, str] = {}
        self.expiries: dict[str, float] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    def _purge_if_expired(self, key: str) -> None:
        exp = self.expiries.get(key)
        if exp is not None and time.time() >= exp:
            self.kv.pop(key, None)
            self.zsets.pop(key, None)
            self.expiries.pop(key, None)

    def ping(self) -> bool:
        if not self.healthy:
            raise ConnectionError("Redis offline")
        return True

    def zrem(self, key: str, member: str) -> int:
        return int(self.zsets.get(key, {}).pop(member, None) is not None)

    def get(self, key: str) -> str | None:
        self._purge_if_expired(key)
        return self.kv.get(key)

    def setex(self, key: str, seconds: int, value: str) -> bool:
        self.kv[key] = value
        self.expiries[key] = time.time() + int(seconds)
        return True

    def ttl(self, key: str) -> int:
        self._purge_if_expired(key)
        if key not in self.kv:
            return -2
        exp = self.expiries.get(key)
        return max(1, int(exp - time.time())) if exp is not None else -1

    def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv or key in self.zsets:
                removed += 1
            self.kv.pop(key, None)
            self.zsets.pop(key, None)
            self.expiries.pop(key, None)
        return removed

    def scan_iter(self, match: str = "*") -> list[str]:
        prefix = match.rstrip("*")
        all_keys = set(self.kv.keys()) | set(self.zsets.keys())
        return [k for k in sorted(all_keys) if k.startswith(prefix)]

    def pipeline(self) -> _FakeRedisPipeline:
        return _FakeRedisPipeline(self)


class _FakeS3Client:
    def __init__(self, *, healthy: bool = True) -> None:
        self.healthy = healthy
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **kwargs: Any) -> dict[str, Any]:
        self.objects[(Bucket, Key)] = {"Body": bytes(Body), **kwargs}
        return {"ETag": "mock-etag"}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        item = self.objects.get((Bucket, Key))
        if item is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "Missing"}}, "GetObject")
        return {"Body": io.BytesIO(item["Body"])}

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        return {"ContentLength": len(self.objects[(Bucket, Key)]["Body"])}

    def delete_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        self.objects.pop((Bucket, Key), None)
        return {}

    def head_bucket(self, Bucket: str) -> dict[str, Any]:
        if not self.healthy:
            raise ConnectionError("S3 offline")
        return {}


def test_alembic_upgrade_downgrade_and_postgres_offline_ddl(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Alembic aplica e reverte toda a base Retail Edition e compila DDL valido para PostgreSQL."""
    db_file = tmp_path / "alembic_test.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file}")

    command.upgrade(cfg, "head")
    dbm = create_database_manager(
        Settings(_env_file=None, app_env="testing", database_url=f"sqlite:///{db_file}", redis_url=None)
    )
    try:
        table_names = set(inspect(dbm.engine).get_table_names()) - {"alembic_version"}
        assert set(Base.metadata.tables.keys()) == table_names
        assert {"audit_logs", "store_settings", "user_channel_bindings"} <= table_names
    finally:
        dbm.dispose()

    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    # Offline DDL para PostgreSQL deve emitir tabelas e indice parcial uq_deliveries_active_slot_start
    capsys.readouterr()
    pg_cfg = Config("alembic.ini")
    pg_cfg.set_main_option("sqlalchemy.url", "postgresql+psycopg://alphatrix:alphatrix@127.0.0.1:5432/alphatrix")
    command.upgrade(pg_cfg, "head", sql=True)
    pg_sql = capsys.readouterr().out
    assert "CREATE TABLE audit_logs" in pg_sql
    assert "CREATE TABLE store_settings" in pg_sql
    assert "CREATE TABLE user_channel_bindings" in pg_sql
    assert "uq_deliveries_active_slot_start" in pg_sql


def test_redis_session_memory_rate_limiter_and_health_integration(tmp_path: Path) -> None:
    """Workers distintos compartilham sessao de 10 min e rate limit no Redis, refletido no /health."""
    fake_redis = _FakeRedisClient(healthy=True)
    worker1_mem = RedisSessionMemoryStore(fake_redis, ttl_seconds=600, max_messages=6)
    worker2_mem = RedisSessionMemoryStore(fake_redis, ttl_seconds=600, max_messages=6)

    worker1_mem.append_message("sess-1", sender="customer", content="Oi, tem cafeteira?")
    worker1_mem.update_working_memory("sess-1", last_agent="sales", entities_patch={"last_sku": "AX-001"})
    snap = worker2_mem.get_snapshot("sess-1")
    assert snap is not None
    assert snap["last_agent"] == "sales"
    assert snap["recent_entities"]["last_sku"] == "AX-001"
    assert snap["message_count"] == 1
    assert snap["ttl_remaining_seconds"] > 0

    rl1 = RedisSlidingWindowRateLimiter(fake_redis, max_requests_per_minute=2, window_seconds=60)
    rl2 = RedisSlidingWindowRateLimiter(fake_redis, max_requests_per_minute=2, window_seconds=60)
    assert rl1.check("ip:login")[0] is True
    assert rl2.check("ip:login")[0] is True
    allowed, retry_after = rl1.check("ip:login")
    assert allowed is False
    assert retry_after >= 1
    # A recusada nao fica registrada: insistir nao aumenta a espera
    assert len(fake_redis.zsets["alphatrix:rl:ip:login"]) == 2

    # Valida reporte de Redis e ObjectStorage no /health
    from app.routes.health import _build_health_report

    settings = Settings(
        _env_file=None,
        app_env="testing",
        database_url=f"sqlite:///{tmp_path / 'h.db'}",
        redis_url=None,
        data_dir=tmp_path / "d",
    )
    settings.ensure_directories()
    dbm = create_database_manager(settings)
    dbm.init_db()
    try:
        storage = LocalObjectStorage(tmp_path / "objects")
        ok_report = _build_health_report(settings, dbm, redis_client=fake_redis, object_storage=storage)
        assert ok_report.status == "healthy"
        assert ok_report.components.redis is not None
        assert ok_report.components.redis.status == "healthy"
        assert ok_report.components.object_storage is not None
        assert ok_report.components.object_storage.status == "healthy"

        fake_redis.healthy = False
        down_report = _build_health_report(settings, dbm, redis_client=fake_redis, object_storage=storage)
        assert down_report.status == "unhealthy"
        assert down_report.components.redis is not None
        assert down_report.components.redis.status == "unhealthy"
    finally:
        dbm.dispose()


def test_object_storage_local_and_s3_contract(tmp_path: Path) -> None:
    """ObjectStorage local e S3 gravam, leem, validam checksum, deletam e bloqueiam path traversal."""
    with pytest.raises(ValueError):
        normalize_storage_key("../segredo.png")
    with pytest.raises(ValueError):
        normalize_storage_key("/etc/passwd")

    local = LocalObjectStorage(tmp_path / "objects")
    stored = local.put_bytes("products/orig/foto.png", b"PNGDATA", content_type="image/png")
    assert stored.key == "products/orig/foto.png"
    assert stored.size_bytes == 7
    assert local.exists(stored.key) is True
    assert local.get_bytes(stored.key) == b"PNGDATA"
    assert local.delete(stored.key) is True
    with pytest.raises(ResourceNotFoundError):
        local.get_bytes(stored.key)

    fake_s3 = _FakeS3Client(healthy=True)
    s3 = S3ObjectStorage(
        bucket="cliente-loja",
        endpoint_url="http://s3.local:9000",
        client=fake_s3,
    )
    obj = s3.put_bytes("products/ai/item.webp", b"WEBPDATA", content_type="image/webp")
    assert obj.url == "http://s3.local:9000/cliente-loja/products/ai/item.webp"
    assert s3.exists(obj.key) is True
    assert s3.get_bytes(obj.key) == b"WEBPDATA"
    assert s3.check_health()["healthy"] is True
    assert s3.delete(obj.key) is True
    with pytest.raises(ResourceNotFoundError):
        s3.get_bytes(obj.key)

    fake_s3.healthy = False
    assert s3.check_health()["healthy"] is False


def test_granular_rbac_staff_whatsapp_binding_and_audit_logs(seeded_client: TestClient) -> None:
    """RBAC granular restringe staff por permissao, registra bindings e gera AuditLog sem vazar segredos."""
    # Redator de auditoria sempre mascara campos sensiveis
    redacted = redact_audit_payload({"email": "a@b.com", "password": "secret", "nested": {"api_key": "xyz"}})
    assert redacted == {"email": "a@b.com", "password": "[REDACTED]", "nested": {"api_key": "[REDACTED]"}}

    # Cliente comum recebe 403 em configuracoes, staff e auditoria
    assert login_customer_with_2fa(seeded_client).status_code == 200
    assert seeded_client.get("/api/v1/admin/audit-logs").status_code == 403
    assert seeded_client.get("/api/v1/admin/staff").status_code == 403
    assert seeded_client.put("/api/v1/admin/store/settings", json={"store_name": "Hack"}).status_code == 403
    seeded_client.post("/api/v1/auth/logout")

    # Admin cria dois staffs com permissoes distintas
    assert login_admin_with_2fa(seeded_client).status_code == 200

    # Staff nunca pode receber platform.manage ou users.manage
    bad_staff = seeded_client.post(
        "/api/v1/admin/staff",
        json={
            "full_name": "Staff Abusivo",
            "email": "bad.staff@alphatrix.local",
            "password": TEST_ADMIN_PASSWORD,
            "permissions": ["users.manage"],
        },
    )
    assert bad_staff.status_code == 422

    rag_pw = f"Stf!{secrets.token_hex(6)}9"
    rag_staff = seeded_client.post(
        "/api/v1/admin/staff",
        json={
            "full_name": "Operador RAG",
            "email": "rag.staff@alphatrix.local",
            "password": rag_pw,
            "permissions": ["rag.manage"],
        },
    )
    assert rag_staff.status_code == 201
    rag_staff_id = rag_staff.json()["id"]

    # Vincula gestor no WhatsApp para futuros comandos WhatsApp Manager
    bind_res = seeded_client.post(
        "/api/v1/admin/staff/whatsapp-binding",
        json={
            "user_id": rag_staff_id,
            "whatsapp_phone": "11999997777",
            "can_manage_catalog": True,
            "can_approve_publish": False,
        },
    )
    assert bind_res.status_code == 201
    assert bind_res.json()["external_id_e164"] == "5511999997777"

    seeded_client.post("/api/v1/auth/logout")

    # Loga como staff rag.manage (2FA obrigatorio usando codigo de recuperacao do setup)
    login_res = seeded_client.post(
        "/api/v1/auth/login",
        json={"email": "rag.staff@alphatrix.local", "password": rag_pw},
    )
    assert login_res.status_code == 200
    rec_code = login_res.json()["recovery_codes"][0]
    verify_res = seeded_client.post(
        "/api/v1/auth/2fa/verify",
        json={"challenge_token": login_res.json()["challenge_token"], "code": rec_code},
    )
    assert verify_res.status_code == 200

    # Staff rag.manage acessa RAG/docs e /admin, mas leva 403 em analytics, store settings, users e audit
    assert seeded_client.get("/admin").status_code == 200
    assert seeded_client.get("/api/v1/admin/documents").status_code == 200
    assert seeded_client.get("/api/v1/admin/rag/status").status_code == 200
    assert seeded_client.get("/api/v1/admin/analytics").status_code == 403
    assert seeded_client.get("/api/v1/admin/operations").status_code == 403
    assert seeded_client.get("/api/v1/admin/staff").status_code == 403
    assert seeded_client.get("/api/v1/admin/audit-logs").status_code == 403
    assert seeded_client.put("/api/v1/admin/store/settings", json={"store_name": "X"}).status_code == 403
    seeded_client.post("/api/v1/auth/logout")

    # Admin confere AuditLog completo
    assert login_admin_with_2fa(seeded_client).status_code == 200
    logs = seeded_client.get("/api/v1/admin/audit-logs").json()["items"]
    actions = {item["action"] for item in logs}
    assert "staff.created" in actions
    assert "channel_binding.upserted" in actions


def test_store_settings_decouples_brand_theme_and_operation_info_agent(tmp_path: Path) -> None:
    """Customizar StoreSettings atualiza vitrine, tokens CSS e o agente de informacoes da operacao sem codigo fixo."""
    from app.main import create_app

    settings = Settings(
        _env_file=None,
        app_env="testing",
        google_api_key=None,
        database_url=f"sqlite:///{tmp_path / 'store.db'}",
        redis_url=None,
        secret_key=f"secret-{secrets.token_hex(24)}",
        data_dir=tmp_path / "d",
        documents_dir=tmp_path / "d/docs",
        vector_store_dir=tmp_path / "d/vec",
        uploads_dir=tmp_path / "d/up",
    )
    app = create_app(settings)
    app.state.chat_service._use_configured_llm = False
    with TestClient(app) as client:
        # Antes de configurar: endpoint publico devolve padrao sem sujar banco
        pub_default = client.get("/api/v1/store/config").json()
        assert pub_default["store_name"] == "ALPHATRIX"
        assert pub_default["persisted"] is False
        assert pub_default["showcase_limit"] == 10

        setup_res, verify_res = setup_admin_with_2fa(
            client,
            {
                "full_name": "Dono Loja",
                "email": "dono@casabela.local",
                "password": TEST_ADMIN_PASSWORD,
            },
        )
        assert setup_res.status_code == 201
        assert verify_res.status_code == 200

        blocked_upd = client.put("/api/v1/admin/store/settings", json={"store_name": "Sem 2FA"})
        assert blocked_upd.status_code == 403
        assert blocked_upd.json()["error"]["details"].get("code") == "WEBSITE_2FA_REQUIRED"

        from app.services.totp_service import compute_totp

        assert (
            client.post(
                "/api/v1/admin/website/branding/unlock-2fa",
                json={"code": compute_totp(setup_res.json()["totp_manual_secret"])},
            ).status_code
            == 200
        )

        upd = client.put(
            "/api/v1/admin/store/settings",
            json={
                "store_name": "Casa Bela",
                "legal_name": "Casa Bela Utilidades Ltda",
                "tagline": "Seleção Especial",
                "address": "Rua das Flores, 500 — Curitiba/PR",
                "showcase_limit": 12,
                "active_theme_slug": "calcados",
                "theme_tokens": {
                    "primary_color": "#112233",
                    "accent_color": "#ff8800",
                    "logo_mark": "CB",
                },
            },
        )
        assert upd.status_code == 200
        data = upd.json()
        assert data["persisted"] is True
        assert data["store_name"] == "Casa Bela"
        assert data["showcase_limit"] == 12
        assert data["active_theme_slug"] == "calcados"

        home_html = client.get("/").text
        assert "Casa Bela" in home_html
        assert "Seleção Especial" in home_html
        assert "Atendimento Casa Bela" in home_html
        assert "--ax-blue: #112233;" in home_html
        assert "--ax-yellow: #ff8800;" in home_html

        # O agente de informacoes da operacao responde com dados da loja configurada, nao texto ALPHATRIX hardcoded
        chat = client.post(
            "/api/v1/chat/message",
            json={"message": "Qual o endereço e horário de funcionamento da loja?"},
        )
        assert chat.status_code == 200
        reply = chat.json()["response"]
        assert "Casa Bela" in reply
        assert "Rua das Flores, 500" in reply
        assert "Av. Paulista" not in reply
