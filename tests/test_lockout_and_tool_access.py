"""O bloqueio por erros vale para todos os processos, e ferramenta confere quem pode usar."""

from __future__ import annotations

import secrets
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database.models import Customer, Delivery, Order, User
from app.exceptions import ConfigurationError, ExternalServiceError
from app.main import create_app
from app.services.totp_service import (
    check_attempt_cooldown,
    clear_failed_attempts,
    record_failed_attempt,
    reset_all_attempt_locks,
)
from app.tools.registry import ToolContext, execute_authorized_tool
from tests.seed_fixtures import (
    FakeRedisLockoutClient,
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_CUSTOMER_EMAIL,
    seed_database,
)


class _BrokenRedisClient:
    """Stub que simula falha de rede/operacao no Redis em producao."""

    def get(self, _key: str) -> None:
        raise OSError("redis connection refused")

    def incr(self, _key: str) -> int:
        raise OSError("redis connection refused")

    def set(self, _key: str, _value: str, ex: int | None = None) -> bool:  # noqa: ARG002
        raise OSError("redis connection refused")

    def delete(self, *_keys: str) -> int:
        raise OSError("redis connection refused")


def _make_worker_app(
    tmp_path: Path,
    *,
    db_file: Path,
    secret_key: str,
    app_env: str = "production",
    redis_client: object | None = None,
):
    data_dir = tmp_path / "shared_data"
    settings = Settings(
        _env_file=None,
        app_env=app_env,
        debug=False if app_env == "production" else True,
        app_domain="loja.alphatrix.test" if app_env == "production" else None,
        secret_key=secret_key,
        database_url=f"sqlite:///{db_file.resolve()}",
        redis_url=None,
        google_api_key=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
        rate_limit_requests_per_minute=500,
    )
    app = create_app(settings)
    app.state.redis_client = redis_client
    return app


def test_two_production_workers_share_2fa_lockout_via_redis() -> None:
    """Simula 2 workers em producao alternando requisicoes sobre o mesmo Redis."""
    reset_all_attempt_locks()
    shared_redis = FakeRedisLockoutClient()
    scope = f"2fa:multiworker:{secrets.token_hex(4)}"
    t0 = 1_800_000_000.0

    # Worker 1 registra erro 1; Worker 2 registra erro 2; Worker 1 registra erro 3 -> bloqueio 30s
    c1, w1 = record_failed_attempt(scope, redis_client=shared_redis, now=t0, allow_memory_fallback=False)
    assert (c1, w1) == (1, 0)

    # Limpa memoria local entre chamadas para provar que nao ha dependencia de estado em processo
    reset_all_attempt_locks()
    c2, w2 = record_failed_attempt(scope, redis_client=shared_redis, now=t0 + 1, allow_memory_fallback=False)
    assert (c2, w2) == (2, 0)

    reset_all_attempt_locks()
    c3, w3 = record_failed_attempt(scope, redis_client=shared_redis, now=t0 + 2, allow_memory_fallback=False)
    assert (c3, w3) == (3, 30)

    # Worker 2 consulta imediatamente e enxerga o bloqueio de 30s + contagem exata do Redis
    reset_all_attempt_locks()
    assert check_attempt_cooldown(scope, redis_client=shared_redis, now=t0 + 5, allow_memory_fallback=False) == 27
    active_cnt, active_wait = record_failed_attempt(
        scope, redis_client=shared_redis, now=t0 + 5, allow_memory_fallback=False
    )
    assert active_cnt == 3
    assert active_wait == 27

    # Apos 30s, erros 4 e 5 -> bloqueio de 60s visivel em qualquer worker
    t1 = t0 + 40
    assert record_failed_attempt(scope, redis_client=shared_redis, now=t1, allow_memory_fallback=False) == (4, 0)
    reset_all_attempt_locks()
    assert record_failed_attempt(scope, redis_client=shared_redis, now=t1 + 1, allow_memory_fallback=False) == (5, 60)

    # Apos 60s, erros 6..10 -> bloqueio de 300s (5 minutos)
    t2 = t1 + 70
    for expected in (6, 7, 8, 9):
        reset_all_attempt_locks()
        assert record_failed_attempt(scope, redis_client=shared_redis, now=t2, allow_memory_fallback=False) == (expected, 0)
    reset_all_attempt_locks()
    assert record_failed_attempt(scope, redis_client=shared_redis, now=t2 + 1, allow_memory_fallback=False) == (10, 300)

    # Limpeza em um worker libera imediatamente no outro
    clear_failed_attempts(scope, redis_client=shared_redis, allow_memory_fallback=False)
    assert check_attempt_cooldown(scope, redis_client=shared_redis, now=t2 + 2, allow_memory_fallback=False) == 0


def test_production_2fa_lockout_fails_closed_without_redis_and_on_redis_failure(tmp_path: Path) -> None:
    """Em producao sem Redis ou com Redis fora do ar, o sistema nao faz fallback silencioso em memoria."""
    with pytest.raises(ConfigurationError):
        check_attempt_cooldown("2fa:prod-missing", redis_client=None, allow_memory_fallback=False)

    with pytest.raises(ExternalServiceError):
        record_failed_attempt(
            "2fa:prod-broken",
            redis_client=_BrokenRedisClient(),
            allow_memory_fallback=False,
        )

    # Em desenvolvimento, fallback em memoria continua permitido
    reset_all_attempt_locks()
    assert check_attempt_cooldown("2fa:dev-fallback", redis_client=None, allow_memory_fallback=True) == 0
    cnt, wait = record_failed_attempt(
        "2fa:dev-fallback",
        redis_client=_BrokenRedisClient(),
        allow_memory_fallback=True,
    )
    assert (cnt, wait) == (1, 0)

    # Validacao HTTP em producao: dois workers compartilhando o mesmo Redis bloqueiam 2FA no 3o erro
    db_file = tmp_path / "multiworker.db"
    shared_secret = f"prod-mw-secret-{secrets.token_hex(24)}"
    shared_redis = FakeRedisLockoutClient()

    worker_a = _make_worker_app(
        tmp_path, db_file=db_file, secret_key=shared_secret, app_env="production", redis_client=shared_redis
    )
    worker_b = _make_worker_app(
        tmp_path, db_file=db_file, secret_key=shared_secret, app_env="production", redis_client=shared_redis
    )

    with (
        TestClient(worker_a, base_url="https://loja.alphatrix.test") as client_a,
        TestClient(worker_b, base_url="https://loja.alphatrix.test") as client_b,
    ):
        with worker_a.state.db_manager.session_factory() as db:
            seed_database(db, settings=worker_a.state.settings)

        login_resp = client_a.post(
            "/api/v1/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
        )
        assert login_resp.status_code == 200
        challenge_token = login_resp.json()["challenge_token"]

        # Erro 1 no worker A, Erro 2 no worker B, Erro 3 no worker A -> bloqueio 30s
        r1 = client_a.post("/api/v1/auth/2fa/verify", json={"challenge_token": challenge_token, "code": "000001"})
        assert r1.status_code == 401
        r2 = client_b.post("/api/v1/auth/2fa/verify", json={"challenge_token": challenge_token, "code": "000002"})
        assert r2.status_code == 401
        r3 = client_a.post("/api/v1/auth/2fa/verify", json={"challenge_token": challenge_token, "code": "000003"})
        assert r3.status_code == 401
        assert "30 segundos" in r3.json()["error"]["message"]

        # Worker B bloqueia imediatamente a 4a tentativa mesmo sem ter recebido o 3o erro
        r4 = client_b.post("/api/v1/auth/2fa/verify", json={"challenge_token": challenge_token, "code": "000004"})
        assert r4.status_code == 401
        assert "bloqueado" in r4.json()["error"]["message"].lower()

    # Worker em producao SEM Redis deve falhar fechado (500 CONFIGURATION_ERROR) no /login
    worker_no_redis = _make_worker_app(
        tmp_path, db_file=db_file, secret_key=shared_secret, app_env="production", redis_client=None
    )
    with TestClient(worker_no_redis, base_url="https://loja.alphatrix.test") as client_no_redis:
        fail_resp = client_no_redis.post(
            "/api/v1/auth/login",
            json={"email": TEST_ADMIN_EMAIL, "password": TEST_ADMIN_PASSWORD},
        )
        assert fail_resp.status_code == 500
        assert fail_resp.json()["error"]["code"] == "CONFIGURATION_ERROR"


def test_backend_tool_authorization_blocks_cross_user_delivery_reschedule_and_order_binding(
    test_app,
) -> None:
    """Garante no backend que ferramentas do agente Delivery nao reagendem entrega de outro cliente."""
    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db, settings=test_app.state.settings)
            admin_user = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
            customer_a = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
            assert admin_user is not None and customer_a is not None

            cust_a_profile = db.scalar(select(Customer).where(Customer.user_id == customer_a.id))
            assert cust_a_profile is not None

            # Cria entrega vinculada ao Cliente A
            created = execute_authorized_tool(
                agent_name="receiving_schedule",
                tool_name="schedule_delivery",
                tool_args={
                    "scheduled_start": "2026-12-22T10:00:00Z",
                    "address": "Rua do Cliente A, 250 - Centro",
                },
                ctx=ToolContext(
                    db=db,
                    rag_service=test_app.state.rag_service,
                    session_id="owner-a",
                    user=customer_a,
                    customer_id=cust_a_profile.id,
                ),
            )
            assert created["ok"] is True
            delivery_id = created["data"]["delivery_id"]

            # Cria outro cliente B
            customer_b = User(
                email="other-buyer@alphatrix.local",
                password_hash=customer_a.password_hash,
                full_name="Outro Cliente B",
                role="customer",
                is_active=True,
                totp_verified=True,
            )
            db.add(customer_b)
            db.flush()
            cust_b_profile = Customer(
                user_id=customer_b.id,
                name="Outro Cliente B",
                email="other-buyer@alphatrix.local",
                phone="11977776666",
            )
            db.add(cust_b_profile)
            db.commit()

            # Cliente B (ou visitante anonimo) NAO pode reagendar entrega do Cliente A
            denied_b = execute_authorized_tool(
                agent_name="receiving_schedule",
                tool_name="reschedule_delivery",
                tool_args={
                    "delivery_id": delivery_id,
                    "new_scheduled_start": "2026-12-22T14:00:00Z",
                },
                ctx=ToolContext(
                    db=db,
                    rag_service=test_app.state.rag_service,
                    session_id="attacker-b",
                    user=customer_b,
                    customer_id=cust_b_profile.id,
                ),
            )
            assert denied_b["ok"] is False
            assert denied_b["error_code"] == "AUTHORIZATION_ERROR"

            denied_anon = execute_authorized_tool(
                agent_name="receiving_schedule",
                tool_name="reschedule_delivery",
                tool_args={
                    "delivery_id": delivery_id,
                    "new_scheduled_start": "2026-12-22T14:00:00Z",
                },
                ctx=ToolContext(
                    db=db,
                    rag_service=test_app.state.rag_service,
                    session_id="anon-attacker",
                    user=None,
                    customer_id=None,
                ),
            )
            assert denied_anon["ok"] is False
            assert denied_anon["error_code"] == "AUTHORIZATION_ERROR"

            # Cliente A (titular) consegue reagendar normalmente
            ok_owner = execute_authorized_tool(
                agent_name="receiving_schedule",
                tool_name="reschedule_delivery",
                tool_args={
                    "delivery_id": delivery_id,
                    "new_scheduled_start": "2026-12-22T14:00:00Z",
                },
                ctx=ToolContext(
                    db=db,
                    rag_service=test_app.state.rag_service,
                    session_id="owner-a",
                    user=customer_a,
                    customer_id=cust_a_profile.id,
                ),
            )
            assert ok_owner["ok"] is True
            assert ok_owner["data"]["status"] == "rescheduled"


def test_schedule_delivery_for_order_checks_owner_and_allows_admin(test_app) -> None:
    """Agendar entrega de um pedido vale para o dono e para admin, nunca para outro cliente."""
    with TestClient(test_app), test_app.state.db_manager.session_factory() as db:
        seed_database(db, settings=test_app.state.settings)
        admin = db.scalar(select(User).where(User.email == TEST_ADMIN_EMAIL))
        owner = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
        intruder = User(
            email="intruder@alphatrix.local",
            password_hash=owner.password_hash,
            full_name="Outro Cliente",
            role="customer",
        )
        order = Order(
            order_number="AX-ENTREGA-1",
            user_id=owner.id,
            subtotal=10,
            total_amount=10,
            shipping_address="Rua do Dono, 1",
        )
        db.add_all([intruder, order])
        db.commit()

        def schedule(user: User, hour: int) -> dict:
            return execute_authorized_tool(
                agent_name="receiving_schedule",
                tool_name="schedule_delivery",
                tool_args={
                    "scheduled_start": f"2030-01-15T{hour}:00:00Z",
                    "order_id": order.id,
                    "address": "Rua do Dono, 1 - Centro",
                },
                ctx=ToolContext(
                    db=db, rag_service=test_app.state.rag_service, session_id="s", user=user
                ),
            )

        assert schedule(intruder, 10)["error_code"] == "AUTHORIZATION_ERROR"
        assert schedule(owner, 12)["ok"] is True
        assert schedule(admin, 16)["ok"] is True
