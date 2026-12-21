"""Testes complementares de auditoria: E1-E12 (concorrencia, outbox, rollback, cache, schema e backups)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
from pathlib import Path
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr, ValidationError
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app.agents.chat_service import ChatService
from app.agents.session_memory import RedisSessionMemoryStore
from app.config import Settings
from app.core.ai.image_generation import GeneratedImageResult
from app.core.ai.product_copy import CommercialCopyResult
from app.core.storage.local import LocalObjectStorage
from app.core.workers.queue import reconcile_queued_ai_jobs
from app.core.workers.tasks import execute_job_by_id
from app.database.models import (
    AIJob,
    Cart,
    Category,
    Delivery,
    NotificationDispatchLog,
    Order,
    Product,
    User,
    WuzapiConfig,
)
from app.exceptions import DomainValidationError
from app.multimodal.vision import VisionAnalysisResult
from app.services import (
    auth_service,
    catalog_admin_service,
    operations_service,
    store_config_service,
    website_branding_service,
)
from app.services.multimodal_service import prune_expired_uploads
from app.services.staff_notifications import retry_pending_notifications
from app.services.totp_service import clear_challenge_failures, register_challenge_failure
from scripts.backup_sqlite import create_data_files_backup, verify_files_archive
from tests.seed_fixtures import TEST_CUSTOMER_EMAIL, login_admin_with_2fa, seed_database


def _minimal_png(tag: bytes = b"ok") -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
        + tag
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def test_concurrent_delivery_partial_overlap_10h_and_11h_prevents_double_booking(
    test_app: FastAPI,
) -> None:
    """Agendamentos simultaneos de 10:00-12:00 e 11:00-13:00 nao podem coexistir."""
    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db)

        def _book_at(hour: int) -> bool:
            with test_app.state.db_manager.session_factory() as db:
                try:
                    operations_service.schedule_delivery_logic(
                        db,
                        scheduled_start=datetime(2026, 12, 30, hour, 0, tzinfo=timezone.utc),
                        company_name=f"Transportadora {hour}h",
                        driver_name=f"Motorista {hour}h",
                    )
                    return True
                except DomainValidationError:
                    return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(_book_at, (10, 11)))

        assert outcomes.count(True) == 1
        assert outcomes.count(False) == 1
        with test_app.state.db_manager.session_factory() as db:
            active = db.scalars(
                select(Delivery).where(
                    Delivery.scheduled_start >= datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc),
                    Delivery.scheduled_start < datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc),
                )
            ).all()
            assert len(active) == 1


def test_concurrent_single_use_recovery_code_and_redis_challenge_failures(
    test_app: FastAPI,
) -> None:
    """Mesmo codigo de recuperacao 2FA so pode ser consumido uma vez sob concorrencia."""
    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db)
            user = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
            assert user is not None
            bundle = auth_service.prepare_totp_enrollment(
                db, user=user, settings=test_app.state.settings, force_new_secret=True
            )
            single_code = bundle["recovery_codes"][0]
            user_id = user.id

        def _consume(_idx: int) -> bool:
            with test_app.state.db_manager.session_factory() as db:
                target = db.get(User, user_id)
                assert target is not None
                return auth_service.verify_user_second_factor(
                    db,
                    user=target,
                    code=single_code,
                    settings=test_app.state.settings,
                )

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(_consume, range(3)))

        assert results.count(True) == 1
        assert results.count(False) == 2

        class _CountingRedis:
            def __init__(self) -> None:
                self.counts: dict[str, int] = {}

            def incr(self, key: str) -> int:
                self.counts[key] = self.counts.get(key, 0) + 1
                return self.counts[key]

            def expire(self, key: str, ttl: int) -> bool:  # noqa: ARG002
                return True

            def delete(self, key: str) -> int:
                return 1 if self.counts.pop(key, None) is not None else 0

        r = _CountingRedis()
        for attempt in range(4):
            assert register_challenge_failure("jti-test", redis_client=r) is False
        assert register_challenge_failure("jti-test", redis_client=r) is True
        clear_challenge_failures("jti-test", redis_client=r)
        assert register_challenge_failure("jti-test", redis_client=r) is False


def test_concurrent_ai_job_atomic_claim_and_reconcile_queued_jobs(
    test_app: FastAPI,
) -> None:
    """Dois workers disputando o mesmo AIJob executam a pipeline apenas uma vez."""
    pipeline_calls = 0

    class _VisionStub:
        provider_name = "stub_v"

        def analyze_image(self, **_kw: Any) -> VisionAnalysisResult:
            return VisionAnalysisResult(
                summary="Jarra elétrica inox 1.8L.",
                product_category="cozinha",
                visual_features=["inox", "base giratoria"],
                colors=["prata"],
                materials=["aco inox"],
                detected_keywords="jarra eletrica",
                image_kind="product",
                provider="stub_v",
                is_live_ai=False,
            )

    class _CopyStub:
        provider_name = "stub_c"

        def generate_copy(self, **_kw: Any) -> CommercialCopyResult:
            return CommercialCopyResult(
                commercial_title="Jarra Elétrica Inox Studio",
                commercial_description="Jarra elétrica com desligamento automático.",
                highlights=["Inox escovado"],
                suggested_tags=["cozinha"],
                provider="stub_c",
                is_live_ai=False,
            )

    class _ImageStub:
        provider_name = "stub_i"

        def generate_product_studio_image(self, **_kw: Any) -> GeneratedImageResult:
            nonlocal pipeline_calls
            pipeline_calls += 1
            time.sleep(0.05)
            return GeneratedImageResult(
                image_bytes=_minimal_png(b"ai"),
                mime_type="image/png",
                provider="stub_i",
                model_name="gemini-2.5-flash-image",
                prompt_used="studio",
                is_live_ai=True,
            )

    with TestClient(test_app):
        storage = LocalObjectStorage(test_app.state.settings.resolved_data_dir / "obj_race")
        with test_app.state.db_manager.session_factory() as db:
            cat = Category(name="Cozinha Race", slug="cozinha-race", description="Teste")
            db.add(cat)
            db.flush()
            prod = Product(
                sku="RACE-AI-1",
                name="Jarra Base",
                slug="jarra-base",
                description="Jarra base para teste concorrente",
                price=Decimal("129.90"),
                category_id=cat.id,
                workflow_status="DRAFT",
            )
            db.add(prod)
            db.flush()
            attached = catalog_admin_service.attach_product_image(
                db,
                product_id=prod.id,
                filename="base.png",
                content=_minimal_png(b"orig"),
                storage=storage,
                role="original",
                is_primary=True,
            )
            job = AIJob(
                id="job_race_001",
                job_type="ai_product_pipeline",
                status="QUEUED",
                product_id=prod.id,
                payload_json={
                    "original_storage_key": attached["storage_key"],
                    "original_image_url": attached["public_url"],
                    "raw_title": "Jarra Base",
                    "raw_description": "Jarra eletrica inox",
                },
            )
            db.add(job)
            db.commit()

        def _run_worker(_idx: int) -> dict[str, Any]:
            with test_app.state.db_manager.session_factory() as db:
                return execute_job_by_id(
                    db,
                    "job_race_001",
                    storage=storage,
                    settings=test_app.state.settings,
                    raise_on_error=False,
                    vision_provider=_VisionStub(),
                    copy_provider=_CopyStub(),
                    image_provider=_ImageStub(),
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            res = list(pool.map(_run_worker, range(2)))

        assert pipeline_calls == 1
        assert any(r["status"] == "COMPLETED" for r in res)
        assert any((r.get("result") or {}).get("workflow_status") == "PENDING_APPROVAL" for r in res)
        with test_app.state.db_manager.session_factory() as db:
            saved = db.get(AIJob, "job_race_001")
            assert saved is not None
            assert saved.attempts == 1

            # Testa reconciliador para job preso em QUEUED antigo
            stale_job = AIJob(
                id="job_stale_002",
                job_type="ai_product_pipeline",
                status="QUEUED",
                product_id=prod.id,
                payload_json={},
                created_at=datetime.now(timezone.utc) - timedelta(seconds=120),
            )
            db.add(stale_job)
            db.commit()

            pushed: list[str] = []

            class _FakeQ:
                def lpush(self, _k: str, val: str) -> int:
                    pushed.append(val)
                    return len(pushed)

            requeued = reconcile_queued_ai_jobs(db, redis_client=_FakeQ(), stale_after_seconds=30)
            assert requeued == 1
            assert pushed == ["job_stale_002"]


def test_redis_session_memory_store_watch_retry_handles_contention() -> None:
    """RedisSessionMemoryStore repete transacao WATCH/MULTI/EXEC quando ha WatchError."""

    class WatchError(Exception):
        pass

    class _WatchPipe:
        def __init__(self, parent: "_WatchRedis") -> None:
            self.parent = parent
            self.key: str | None = None
            self.pending_set: tuple[str, int, str] | None = None

        def watch(self, key: str) -> None:
            self.key = key

        def get(self, key: str) -> str | None:
            return self.parent.data.get(key)

        def multi(self) -> None:
            return None

        def setex(self, key: str, ttl: int, val: str) -> None:  # noqa: ARG002
            self.pending_set = (key, ttl, val)

        def execute(self) -> None:
            self.parent.exec_calls += 1
            if self.parent.fail_first:
                self.parent.fail_first = False
                raise WatchError("Simulated concurrent mutation")
            if self.pending_set:
                k, _ttl, v = self.pending_set
                self.parent.data[k] = v

        def reset(self) -> None:
            self.pending_set = None

    class _WatchRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}
            self.fail_first = True
            self.exec_calls = 0

        def pipeline(self, transaction: bool = True) -> _WatchPipe:  # noqa: ARG002
            return _WatchPipe(self)

        def get(self, key: str) -> str | None:
            return self.data.get(key)

        def setex(self, key: str, ttl: int, val: str) -> None:  # noqa: ARG002
            self.data[key] = val

        def ttl(self, _key: str) -> int:
            return 590

    fake_r = _WatchRedis()
    store = RedisSessionMemoryStore(fake_r, ttl_seconds=600, max_messages=6)
    snap = store.append_message("sess-watch", sender="user", content="Primeira msg")
    assert fake_r.exec_calls == 2
    assert snap["message_count"] == 1
    assert snap["messages"][0]["content"] == "Primeira msg"


def test_webhook_transient_error_allows_retry_and_outbox_resends_failed_reply(
    test_app: FastAPI,
) -> None:
    """Erro transitorio no webhook libera claim (503) para reentrega; falha de envio cai no outbox."""
    should_fail_send = True
    outbound: list[dict[str, Any]] = []

    def _wuzapi_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat/send/text":
            if should_fail_send:
                return httpx.Response(503, json={"error": "gateway busy"})
            import json as _json

            outbound.append(_json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"code": 200, "data": {"Id": "OUT-RETRY-1"}})
        return httpx.Response(200, json={"data": {"Connected": True, "LoggedIn": True}})

    test_app.state.wuzapi_http_transport = httpx.MockTransport(_wuzapi_handler)
    test_app.state.chat_service = ChatService(
        settings=test_app.state.settings,
        rag_service=test_app.state.rag_service,
        use_configured_llm=False,
    )

    with TestClient(test_app) as client:
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db)

        assert login_admin_with_2fa(client).status_code == 200
        cfg_res = client.put(
            "/api/v1/admin/integrations/wuzapi/config",
            json={
                "base_url": "http://wuzapi.local:8080",
                "user_token": "tok-retry-1",
                "webhook_secret": "sec-retry-123",
            },
        )
        assert cfg_res.status_code == 200
        client.post("/api/v1/auth/logout")

        event_payload = {
            "type": "Message",
            "event": {
                "Info": {"ID": "WAMID-RETRY-1", "Chat": "5511977770000@s.whatsapp.net", "IsFromMe": False},
                "Message": {"conversation": "Qual o preco da AKI-001?"},
            },
        }

        orig_process = test_app.state.chat_service.process_message

        def _failing_once(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("Transient LLM outage")

        # 1) Falha antes de concluir processamento -> HTTP 503 e claim liberado
        test_app.state.chat_service.process_message = _failing_once  # type: ignore[method-assign]
        res_fail = client.post(
            "/api/v1/webhooks/wuzapi",
            headers={"X-Wuzapi-Webhook-Secret": "sec-retry-123"},
            json=event_payload,
        )
        assert res_fail.status_code == 503

        # 2) Reentrega do mesmo WAMID agora processa (nao e descartada), mas Wuzapi falha envio -> outbox pending_retry
        test_app.state.chat_service.process_message = orig_process  # type: ignore[method-assign]
        res_ok = client.post(
            "/api/v1/webhooks/wuzapi",
            headers={"X-Wuzapi-Webhook-Secret": "sec-retry-123"},
            json=event_payload,
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["status"] == "processed"
        assert res_ok.json()["reply_sent_via_wuzapi"] is False

        with test_app.state.db_manager.session_factory() as db:
            pending = db.scalars(
                select(NotificationDispatchLog).where(
                    NotificationDispatchLog.status == "pending_retry",
                    NotificationDispatchLog.reference_code == "WAMID-RETRY-1",
                )
            ).all()
            assert len(pending) == 1

            # 3) Gateway volta -> worker de outbox reenvia com sucesso
            should_fail_send = False
            retry_report = retry_pending_notifications(
                db,
                settings=test_app.state.settings,
                wuzapi_transport=test_app.state.wuzapi_http_transport,
                ignore_backoff=True,
            )
            assert retry_report["sent"] == 1
            assert len(outbound) == 1

            updated = db.get(NotificationDispatchLog, pending[0].id)
            assert updated is not None
            assert updated.status == "sent"
            assert updated.external_id == "OUT-RETRY-1"


def test_delivery_schedule_idempotency_key_and_storage_compensating_rollback(
    seeded_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idempotency-Key em entrega devolve mesmo agendamento; falha no SQL limpa arquivo do storage."""
    payload = {
        "target_date": "2026-12-31",
        "slot_time": "10:00",
        "company_name": "Expresso Alpha",
        "driver_name": "Carlos Silva",
    }
    first = seeded_client.post(
        "/api/v1/deliveries/schedule",
        headers={"Idempotency-Key": "deliv-idem-001"},
        json=payload,
    )
    second = seeded_client.post(
        "/api/v1/deliveries/schedule",
        headers={"Idempotency-Key": "deliv-idem-001"},
        json=payload,
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["delivery_id"] == second.json()["delivery_id"]

    # Sem Idempotency-Key o mesmo horario retorna conflito 422
    conflict = seeded_client.post("/api/v1/deliveries/schedule", json=payload)
    assert conflict.status_code == 422

    # Compensating rollback quando db.commit falha apos storage.put_bytes
    app = seeded_client.app
    storage = LocalObjectStorage(app.state.settings.resolved_data_dir / "obj_comp")
    saved_keys: list[str] = []
    orig_put = storage.put_bytes

    def _spy_put(key: str, data: bytes, *, content_type: str = "application/octet-stream") -> Any:
        saved_keys.append(key)
        return orig_put(key, data, content_type=content_type)

    monkeypatch.setattr(storage, "put_bytes", _spy_put)
    with app.state.db_manager.session_factory() as db:
        monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("Forced SQL failure")))
        with pytest.raises(RuntimeError, match="Forced SQL failure"):
            website_branding_service.upload_active_favicon(
                db,
                filename="favicon.png",
                content=_minimal_png(b"fav"),
                storage=storage,
                settings=app.state.settings,
            )

    assert len(saved_keys) == 1
    assert storage.exists(saved_keys[0]) is False


def test_store_settings_cache_invalidation_uploads_prune_schema_prod_guard_and_files_backup(
    test_app: FastAPI, tmp_path: Path
) -> None:
    """Valida cache StoreSettings, limpeza TTL de uploads, schema E6/E8, guardrails prod e backup."""
    # 1) Guardrails de producao E11
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            worker_mode="redis",
            secret_key=SecretStr("A-Very-Strong-Random-Production-Secret-Key-99999"),
            database_url="sqlite:///./data/relative.db",
        )
    with pytest.raises(ValidationError):
        Settings(
            app_env="production",
            worker_mode="redis",
            secret_key=SecretStr("A-Very-Strong-Random-Production-Secret-Key-99999"),
            database_url="postgresql+psycopg://user:pass@db:5432/alphatrix",
            redis_url=None,
        )

    with TestClient(test_app):
        with test_app.state.db_manager.session_factory() as db:
            seed_database(db)

            # 2) Cache de StoreSettings e invalidacao imediata ao atualizar
            store_config_service.invalidate_store_settings_cache(db)
            snap1 = store_config_service.get_store_settings_snapshot(db, settings=test_app.state.settings)
            updated = store_config_service.update_store_settings(
                db,
                payload={"store_name": "ALPHATRIX Cache Atualizado"},
                settings=test_app.state.settings,
            )
            assert updated["store_name"] == "ALPHATRIX Cache Atualizado"
            snap2 = store_config_service.get_store_settings_snapshot(db, settings=test_app.state.settings)
            assert snap2["store_name"] == "ALPHATRIX Cache Atualizado"
            assert snap2["store_name"] != snap1["store_name"] or snap1["persisted"]

            # 3) Schema constraints E6 & indexes E8
            insp = inspect(test_app.state.db_manager.engine)
            assert "uq_carts_user_active" in {i["name"] for i in insp.get_indexes("carts")}
            assert "ix_reservations_status_expires" in {i["name"] for i in insp.get_indexes("reservations")}
            assert "ix_human_handoffs_status_priority_created" in {
                i["name"] for i in insp.get_indexes("human_handoffs")
            }
            assert "ix_dispatch_logs_event_created" in {
                i["name"] for i in insp.get_indexes("notification_dispatch_logs")
            }

            user = db.scalar(select(User).where(User.email == TEST_CUSTOMER_EMAIL))
            assert user is not None
            db.add(Cart(session_token="active-cart-1", user_id=user.id, status="active"))
            db.commit()
            with pytest.raises(IntegrityError):
                db.add(Cart(session_token="active-cart-2", user_id=user.id, status="active"))
                db.commit()
            db.rollback()

            with pytest.raises(IntegrityError):
                db.add(
                    Order(
                        order_number="ORD-BAD-STATUS",
                        user_id=user.id,
                        status="invalid_status_xyz",
                        subtotal=Decimal("10.00"),
                        shipping_fee=Decimal("0.00"),
                        total_amount=Decimal("10.00"),
                        shipping_address="Rua A, 100",
                    )
                )
                db.commit()
            db.rollback()

    # 4) Limpeza TTL de uploads
    uploads_dir = tmp_path / "uploads_prune"
    uploads_dir.mkdir(parents=True)
    old_file = uploads_dir / "old_tts.wav"
    fresh_file = uploads_dir / "fresh_tts.wav"
    keep_file = uploads_dir / ".gitkeep"
    old_file.write_bytes(b"RIFF")
    fresh_file.write_bytes(b"RIFF")
    keep_file.write_bytes(b"")
    past = time.time() - 3600
    os.utime(old_file, (past, past))
    removed = prune_expired_uploads(uploads_dir, max_age_seconds=300)
    assert removed == 1
    assert not old_file.exists()
    assert fresh_file.exists()
    assert keep_file.exists()

    # 5) Backup e verificacao dos arquivos locais (documents + vector_store + objects)
    fake_data = tmp_path / "data_for_backup"
    (fake_data / "documents").mkdir(parents=True)
    (fake_data / "vector_store").mkdir(parents=True)
    (fake_data / "documents" / "cat.pdf").write_bytes(b"%PDF-1.4\n")
    (fake_data / "vector_store" / "index.integrity.sha256").write_text("abc", encoding="utf-8")
    archive = create_data_files_backup(fake_data, tmp_path / "out_backups")
    rep = verify_files_archive(archive)
    assert rep["files_count"] >= 2
    assert rep["has_faiss_integrity_seal"] is True
