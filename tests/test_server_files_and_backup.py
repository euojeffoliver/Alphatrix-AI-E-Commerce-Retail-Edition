"""Arquivos do servidor, copia e restauracao do banco, e o relatorio de saude."""

from __future__ import annotations

import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
import yaml

from app.config import Settings
from app.core.observability import init_observability
from app.core.workers.queue import publish_worker_heartbeat
from app.main import create_app


ROOT = Path(__file__).resolve().parent.parent


def test_production_deploy_manifests_and_docs_exist_without_hardcoded_secrets() -> None:
    """Valida compose de producao, Caddy, template .env.prod, docs VPS/backup e CI."""
    required_files = [
        ROOT / "Dockerfile",
        ROOT / "deploy" / "docker-compose.prod.yml",
        ROOT / "deploy" / "caddy" / "Caddyfile",
        ROOT / "deploy" / ".env.prod.example",
        ROOT / "deploy" / "docs" / "INSTALL_VPS.md",
        ROOT / "deploy" / "docs" / "BACKUP_RESTORE.md",
        ROOT / "scripts" / "backup_postgres.sh",
        ROOT / "scripts" / "restore_postgres.sh",
        ROOT / ".github" / "workflows" / "ci.yml",
    ]
    for path in required_files:
        assert path.exists(), f"Missing production artifact: {path}"

    dockerfile_txt = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY alembic.ini" in dockerfile_txt
    assert "COPY alembic" in dockerfile_txt

    compose_txt = (ROOT / "deploy" / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "pgvector/pgvector:pg16" in compose_txt
    assert "app.core.workers.runner" in compose_txt
    assert "alembic upgrade head" in compose_txt
    assert "minio" not in compose_txt.lower()
    assert yaml.safe_load(compose_txt)["services"]["app"]["environment"]["STORAGE_BACKEND"] == "${STORAGE_BACKEND:-local}"
    assert "caddy:2-alpine" in compose_txt

    env_prod_txt = (ROOT / "deploy" / ".env.prod.example").read_text(encoding="utf-8")
    assert 'APP_ENV="production"' in env_prod_txt
    assert 'WORKER_MODE="redis"' in env_prod_txt
    assert "GOOGLE_API_KEY=\"\"" in env_prod_txt
    assert "AIza" not in env_prod_txt

    ci_txt = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "pgvector/pgvector:pg16" in ci_txt
    assert "alembic upgrade head" in ci_txt
    assert "pytest -q" in ci_txt


def test_backup_and_restore_shell_scripts_syntax_and_safety() -> None:
    """Scripts de backup/restore PostgreSQL devem ser validos em bash e exigir set -euo pipefail."""
    backup_sh = ROOT / "scripts" / "backup_postgres.sh"
    restore_sh = ROOT / "scripts" / "restore_postgres.sh"

    for script in (backup_sh, restore_sh):
        content = script.read_text(encoding="utf-8")
        assert "set -euo pipefail" in content
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr

    assert "pg_dump" in backup_sh.read_text(encoding="utf-8")
    assert "pg_restore" in restore_sh.read_text(encoding="utf-8")


def test_observability_hooks_and_health_worker_reporting(tmp_path: Path) -> None:
    """Health reporta status do worker (inline vs redis heartbeat) e observabilidade inicia segura."""
    data_dir = tmp_path / "p6_data"
    settings = Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        secret_key="phase6-observability-secret-key-at-least-32-chars",
        database_url=f"sqlite:///{tmp_path / 'p6.db'}",
        redis_url=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
        sentry_dsn="https://examplePublicKey@o0.ingest.sentry.io/0",
        otel_enabled=True,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        obs = init_observability(settings, app)
        assert obs["service_name"] == "alphatrix-retail"

        health = client.get("/health")
        assert health.status_code == 200
        payload = health.json()
        assert payload["components"]["worker"]["status"] == "ready"
        assert payload["components"]["worker"]["details"]["mode"] == "inline_fallback"

        class _HbRedis:
            def __init__(self) -> None:
                self.kv: dict[str, str] = {}

            def ping(self) -> bool:
                return True

            def setex(self, key: str, ttl: int, val: str) -> bool:  # noqa: ARG002
                self.kv[key] = val
                return True

            def get(self, key: str) -> str | None:
                return self.kv.get(key)

        fake_redis = _HbRedis()
        publish_worker_heartbeat(fake_redis, ttl_seconds=60)
        app.state.redis_client = fake_redis
        health_redis = client.get("/api/v1/health")
        assert health_redis.status_code == 200
        worker_comp = health_redis.json()["components"]["worker"]
        assert worker_comp["status"] == "healthy"
        assert worker_comp["details"]["mode"] == "redis"
        assert worker_comp["details"]["alive"] is True
