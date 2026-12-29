"""Testes de exclusividade de agenda de entregas (restricao de exclusao PostgreSQL 23P01 e concorrencia real)."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.database.models import Delivery
from app.exceptions import DomainValidationError
from app.services import operations_service

ROOT = Path(__file__).resolve().parent.parent


class _FakePgExclusionOrig(Exception):
    """Simula psycopg2.errors.ExclusionViolation (SQLSTATE 23P01)."""

    pgcode = "23P01"
    diag = SimpleNamespace(constraint_name="ex_deliveries_no_active_overlap")


class _FakeIdemUniqueOrig(Exception):
    """Simula corrida de chave unica em uq_deliveries_idempotency_key."""

    pgcode = "23505"
    diag = SimpleNamespace(constraint_name="uq_deliveries_idempotency_key")


def test_delivery_overlap_pg_23p01_returns_clear_conflict_message(test_app, monkeypatch) -> None:
    """Mesmo se um race passar pelo check em aplicacao, SQLSTATE 23P01 retorna erro claro com horarios livres."""
    test_app.state.db_manager.init_db()
    with test_app.state.db_manager.session_factory() as db:
        # Primeiro cria um agendamento real para testar tambem o fluxo de reagendamento
        created = operations_service.schedule_delivery_logic(
            db,
            scheduled_start=datetime(2027, 2, 10, 10, 0, tzinfo=timezone.utc),
            company_name="Distribuidora Alfa",
            driver_name="Marcos",
            defer_external_sync=True,
        )
        delivery_id = created["delivery_id"]

        original_commit = db.commit

        def _raise_exclusion_once():
            raise IntegrityError(
                "INSERT INTO deliveries ...",
                {},
                _FakePgExclusionOrig(
                    'conflicting key value violates exclusion constraint "ex_deliveries_no_active_overlap"'
                ),
            )

        # Simula colisao 23P01 no INSERT (schedule_delivery_logic)
        monkeypatch.setattr(db, "commit", _raise_exclusion_once)
        with pytest.raises(DomainValidationError) as exc_sched:
            operations_service.schedule_delivery_logic(
                db,
                scheduled_start=datetime(2027, 2, 10, 14, 0, tzinfo=timezone.utc),
                company_name="Distribuidora Beta",
                driver_name="Lucas",
                defer_external_sync=True,
            )
        msg_sched = exc_sched.value.message.lower()
        assert "conflict" in msg_sched
        assert "ocupado simultaneamente" in msg_sched
        assert exc_sched.value.details.get("db_constraint_conflict") is True
        assert isinstance(exc_sched.value.details.get("available_slots_for_date"), list)

        # Simula colisao 23P01 no UPDATE (reschedule_delivery_logic)
        with pytest.raises(DomainValidationError) as exc_resched:
            operations_service.reschedule_delivery_logic(
                db,
                delivery_id=delivery_id,
                new_scheduled_start=datetime(2027, 2, 10, 16, 0, tzinfo=timezone.utc),
            )
        msg_resched = exc_resched.value.message.lower()
        assert "conflict" in msg_resched
        assert "ocupado simultaneamente" in msg_resched
        assert exc_resched.value.details.get("db_constraint_conflict") is True

        monkeypatch.setattr(db, "commit", original_commit)


def test_delivery_concurrent_idempotency_key_returns_replay_instead_of_conflict(
    test_app, monkeypatch
) -> None:
    """Corrida em uq_deliveries_idempotency_key devolve replay idempotente sem falso conflito de agenda."""
    test_app.state.db_manager.init_db()
    with test_app.state.db_manager.session_factory() as db:
        idem = "idem-concurrent-delivery-001"
        first = operations_service.schedule_delivery_logic(
            db,
            scheduled_start=datetime(2027, 2, 11, 10, 0, tzinfo=timezone.utc),
            company_name="Fornecedor Idem",
            idempotency_key=idem,
            defer_external_sync=True,
        )

        # Simula segunda thread que nao viu a linha antes do INSERT e bateu em uq_deliveries_idempotency_key
        real_scalar = db.scalar
        calls = {"n": 0}

        def _stale_first_scalar(stmt, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return real_scalar(stmt, *args, **kwargs)

        monkeypatch.setattr(db, "scalar", _stale_first_scalar)
        monkeypatch.setattr(
            db,
            "commit",
            lambda: (_ for _ in ()).throw(
                IntegrityError("INSERT ...", {}, _FakeIdemUniqueOrig("uq_deliveries_idempotency_key"))
            ),
        )

        replayed = operations_service.schedule_delivery_logic(
            db,
            scheduled_start=datetime(2027, 2, 11, 14, 0, tzinfo=timezone.utc),
            company_name="Fornecedor Idem",
            idempotency_key=idem,
            defer_external_sync=True,
        )
        assert replayed["delivery_id"] == first["delivery_id"]
        assert replayed["idempotent_replay"] is True


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="Defina TEST_POSTGRES_URL (PostgreSQL real) para validar restricao de exclusao GiST e concorrencia.",
)
def test_real_postgresql_exclusion_constraint_blocks_concurrent_overlapping_deliveries() -> None:
    """Valida em PostgreSQL real: migration Alembic, constraint ex_deliveries_no_active_overlap e 2 threads concorrentes."""
    pg_url = os.environ["TEST_POSTGRES_URL"]
    env = os.environ.copy()
    env["DATABASE_URL"] = pg_url
    env.setdefault("SECRET_KEY", "pg-concurrency-test-secret-key-at-least-32-chars")

    # Aplica todas as migrations Alembic no PostgreSQL real
    upgrade = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert upgrade.returncode == 0, f"alembic upgrade head falhou: {upgrade.stderr}"

    engine = create_engine(pg_url, future=True)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)

    try:
        with engine.begin() as conn:
            # Confirma que a restricao de exclusao GiST existe no catalogo do PostgreSQL
            constraint_type = conn.execute(
                text(
                    "SELECT contype FROM pg_constraint "
                    "WHERE conname = 'ex_deliveries_no_active_overlap'"
                )
            ).scalar()
            assert constraint_type == "x", "Constraint de exclusao ex_deliveries_no_active_overlap ausente no PostgreSQL"

            # Limpa agendamentos da data reservada para o teste
            conn.execute(
                text(
                    "DELETE FROM deliveries "
                    "WHERE scheduled_start >= '2029-05-15T00:00:00Z' "
                    "AND scheduled_start < '2029-05-16T00:00:00Z'"
                )
            )

        # Dois agendamentos simultaneos em conexoes separadas (10:00-12:00 e 11:00-13:00)
        barrier = threading.Barrier(2)

        def _book_slot(hour: int, company: str) -> tuple[str, object]:
            with SessionLocal() as session:
                barrier.wait(timeout=10)
                try:
                    res = operations_service.schedule_delivery_logic(
                        session,
                        scheduled_start=datetime(2029, 5, 15, hour, 0, tzinfo=timezone.utc),
                        company_name=company,
                        driver_name="Motorista PG",
                        defer_external_sync=True,
                    )
                    return ("ok", res["delivery_id"])
                except DomainValidationError as exc:
                    return ("conflict", exc.message)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_book_slot, 10, "Transportadora PG 1")
            f2 = pool.submit(_book_slot, 11, "Transportadora PG 2")
            outcomes = [f1.result(), f2.result()]

        ok_outcomes = [o for o in outcomes if o[0] == "ok"]
        conflict_outcomes = [o for o in outcomes if o[0] == "conflict"]
        assert len(ok_outcomes) == 1, f"Esperado exatamente 1 sucesso concorrente, obtido: {outcomes}"
        assert len(conflict_outcomes) == 1, f"Esperado exatamente 1 conflito concorrente, obtido: {outcomes}"
        assert "conflict" in str(conflict_outcomes[0][1]).lower()

        # Bypass direto em SQL (ignorando advisory lock/app): o proprio PostgreSQL bloqueia com 23P01
        with SessionLocal() as s1, SessionLocal() as s2:
            d1 = Delivery(
                scheduled_start=datetime(2029, 5, 15, 14, 0, tzinfo=timezone.utc),
                scheduled_end=datetime(2029, 5, 15, 16, 0, tzinfo=timezone.utc),
                status="scheduled",
                address="Doca PG Direta 1",
            )
            s1.add(d1)
            s1.commit()

            d2_overlap = Delivery(
                scheduled_start=datetime(2029, 5, 15, 15, 0, tzinfo=timezone.utc),
                scheduled_end=datetime(2029, 5, 15, 17, 0, tzinfo=timezone.utc),
                status="scheduled",
                address="Doca PG Direta 2",
            )
            s2.add(d2_overlap)
            with pytest.raises(IntegrityError) as pg_exc:
                s2.commit()
            s2.rollback()
            assert getattr(pg_exc.value.orig, "sqlstate", None) == "23P01"

            # Entrega cancelada na mesma faixa NAO bloqueia novo agendamento
            d1.status = "cancelled"
            s1.commit()

            d3_after_cancel = Delivery(
                scheduled_start=datetime(2029, 5, 15, 14, 0, tzinfo=timezone.utc),
                scheduled_end=datetime(2029, 5, 15, 16, 0, tzinfo=timezone.utc),
                status="scheduled",
                address="Doca PG Reaberta",
            )
            s2.add(d3_after_cancel)
            s2.commit()
            assert d3_after_cancel.id is not None
    finally:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM deliveries "
                    "WHERE scheduled_start >= '2029-05-15T00:00:00Z' "
                    "AND scheduled_start < '2029-05-16T00:00:00Z'"
                )
            )
        engine.dispose()
