"""Testes da Fase 4: Worker Redis/Inline, Gemini Vision/Copy, Nano Banana e Pipeline de Aprovacao."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from app.core.ai.image_generation import (
    GeminiNanoBananaImageProvider,
    GeneratedImageResult,
)
from app.core.ai.product_copy import CommercialCopyResult
from app.core.workers.queue import (
    RedisJobQueue,
    publish_worker_heartbeat,
    read_worker_heartbeat,
)
from app.core.workers.runner import process_next_redis_job
from app.database.models import AIJob, AuditLog, Product, ProductVersion
from app.multimodal.vision import VisionAnalysisResult
from app.services import catalog_admin_service
from app.services.ai_product_pipeline import run_ai_product_pipeline
from tests.seed_fixtures import login_admin_with_2fa


def _png_bytes(tag: bytes = b"orig") -> bytes:
    # Assinatura PNG valida seguida de bytes diferenciaveis para SHA-256 distinto
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
        + tag
        + b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


class _StubVision:
    provider_name = "stub_vision"

    def analyze_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        user_caption: str | None = None,
    ) -> VisionAnalysisResult:
        return VisionAnalysisResult(
            summary="Fone de ouvido sem fio preto fosco com estojo de carga.",
            product_category="eletronicos",
            visual_features=["preto fosco", "estojo compacto"],
            colors=["preto"],
            materials=["abs"],
            detected_keywords="fone bluetooth preto",
            image_kind="product",
            provider=self.provider_name,
            is_live_ai=False,
        )


class _StubCopyHallucinatingPrice:
    provider_name = "stub_copy"

    def generate_copy(self, **kwargs: Any) -> CommercialCopyResult:
        from app.core.ai.product_copy import sanitize_no_invented_pricing_or_stock

        raw_desc = "Som limpo com grave equilibrado. Apenas R$ 49,90 por tempo limitado com 500 unidades!"
        return CommercialCopyResult(
            commercial_title=sanitize_no_invented_pricing_or_stock("Fone Bluetooth Pro Studio R$ 49,90"),
            commercial_description=sanitize_no_invented_pricing_or_stock(raw_desc),
            highlights=["Bateria duradoura", "Estojo compacto"],
            suggested_tags=["fone", "bluetooth"],
            provider=self.provider_name,
            is_live_ai=False,
        )


class _StubImageProvider:
    provider_name = "stub_nano_banana"

    def generate_product_studio_image(self, **kwargs: Any) -> GeneratedImageResult:
        return GeneratedImageResult(
            image_bytes=_png_bytes(b"nano-studio"),
            mime_type="image/png",
            provider=self.provider_name,
            model_name="gemini-2.5-flash-image",
            prompt_used="preserve product identity",
            is_live_ai=True,
        )


class _FakeRedis:
    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.kv: dict[str, str] = {}

    def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    def rpop(self, key: str) -> str | None:
        arr = self.lists.get(key) or []
        return arr.pop() if arr else None

    def brpop(self, key: str, timeout: int = 0) -> tuple[str, str] | None:  # noqa: ARG002
        val = self.rpop(key)
        return (key, val) if val is not None else None

    def setex(self, key: str, ttl: int, value: str) -> bool:  # noqa: ARG002
        self.kv[key] = value
        return True

    def get(self, key: str) -> str | None:
        return self.kv.get(key)


def test_ai_pipeline_preserves_original_image_price_and_dispatches_whatsapp(
    seeded_client: TestClient,
) -> None:
    """Pipeline preserva foto original e preco SQL, gera imagem studio e despacha previa WhatsApp."""
    assert login_admin_with_2fa(seeded_client).status_code == 200
    cat_id = seeded_client.post(
        "/api/v1/admin/website/categories", json={"name": "Áudio Smart"}
    ).json()["id"]
    prod = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Fone Basico Inicial",
            "sku": "FON-AI-01",
            "category_id": cat_id,
            "price": "199.90",
            "quantity_available": 7,
            "description": "Descricao inicial simples.",
        },
    ).json()
    seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/images",
        files={"file": ("fone-orig.png", _png_bytes(b"orig"), "image/png")},
        data={"role": "original", "is_primary": "true"},
    )

    sent_whatsapp: list[tuple[str, str]] = []

    def fake_ws(phone: str, msg: str) -> dict[str, Any]:
        sent_whatsapp.append((phone, msg))
        return {"ok": True, "provider": "wuzapi", "external_id": "msg-42"}

    db_manager = seeded_client.app.state.db_manager
    storage = seeded_client.app.state.object_storage
    with db_manager.session_factory() as db:
        result = run_ai_product_pipeline(
            db,
            product_id=prod["id"],
            storage=storage,
            settings=seeded_client.app.state.settings,
            approver_phone_e164="+5511999998888",
            vision_provider=_StubVision(),
            copy_provider=_StubCopyHallucinatingPrice(),
            image_provider=_StubImageProvider(),
            whatsapp_sender=fake_ws,
            source_channel="whatsapp_manager",
        )

    assert Decimal(result["official_price"]) == Decimal("199.90")
    assert "49,90" not in result["commercial_title"]
    assert "49,90" not in result["commercial_description"]
    assert "500 unidades" not in result["commercial_description"]
    assert result["workflow_status"] == "PENDING_APPROVAL"
    assert len(sent_whatsapp) == 1
    assert "R$ 199,90" in sent_whatsapp[0][1]
    assert "APROVAR APR-" in sent_whatsapp[0][1]

    # Confirma que imagem original foi preservada e nova ai_generated criada
    detail = seeded_client.get(f"/api/v1/admin/website/products/{prod['id']}").json()
    roles = {img["role"]: img for img in detail["images"]}
    assert "original" in roles and "ai_generated" in roles
    assert roles["original"]["storage_key"] != roles["ai_generated"]["storage_key"]
    assert roles["ai_generated"]["is_primary"] is True
    assert seeded_client.get(roles["original"]["public_url"]).content == _png_bytes(b"orig")
    assert seeded_client.get(roles["ai_generated"]["public_url"]).content == _png_bytes(b"nano-studio")
    assert Decimal(detail["price"]) == Decimal("199.90")
    assert detail["inventory"]["sellable_quantity"] == 7

    # Web admin nao publica diretamente
    code = sent_whatsapp[0][1].split("Codigo: ")[1].splitlines()[0].strip()
    assert (
        seeded_client.post(
            f"/api/v1/admin/website/approvals/{result['approval_id']}/decide",
            json={"approval_code": code, "decision": "approve"},
        ).status_code
        == 403
    )


def test_worker_redis_queue_nano_banana_and_failure_recovery(
    seeded_client: TestClient,
) -> None:
    """Worker Redis processa Nano Banana real via mock SDK e recupera falhas sem corromper item publicado."""
    assert login_admin_with_2fa(seeded_client).status_code == 200
    cat_id = seeded_client.post(
        "/api/v1/admin/website/categories", json={"name": "Casa Conectada"}
    ).json()["id"]
    prod = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Luminaria Smart",
            "sku": "LUM-WRK-02",
            "category_id": cat_id,
            "price": "149.00",
            "quantity_available": 5,
            "description": "Luminaria Wi-Fi.",
        },
    ).json()
    seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/images",
        files={"file": ("lum.png", _png_bytes(b"lum-raw"), "image/png")},
        data={"role": "original", "is_primary": "true"},
    )

    fake_redis = _FakeRedis()
    hb = publish_worker_heartbeat(fake_redis, ttl_seconds=60)
    assert hb["alive"] is True
    assert read_worker_heartbeat(fake_redis)["alive"] is True

    class _FakeGenAIClient:
        class models:
            @staticmethod
            def generate_content(**kwargs: Any) -> Any:
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=SimpleNamespace(
                                parts=[
                                    SimpleNamespace(
                                        inline_data=SimpleNamespace(
                                            data=_png_bytes(b"gen-sdk"),
                                            mime_type="image/png",
                                        )
                                    )
                                ]
                            )
                        )
                    ]
                )

    nano_provider = GeminiNanoBananaImageProvider(
        settings=seeded_client.app.state.settings,
        client=_FakeGenAIClient(),
    )
    db_manager = seeded_client.app.state.db_manager
    storage = seeded_client.app.state.object_storage

    with db_manager.session_factory() as db:
        q = RedisJobQueue(fake_redis, seeded_client.app.state.settings)
        queued = q.enqueue_ai_pipeline(
            db,
            product_id=prod["id"],
            payload={"style_hint": "hero_white", "source_channel": "whatsapp_manager"},
            storage=storage,
        )
        assert queued["status"] == "QUEUED"

    job_res = process_next_redis_job(
        db_manager.session_factory,
        redis_client=fake_redis,
        storage=storage,
        settings=seeded_client.app.state.settings,
        vision_provider=_StubVision(),
        copy_provider=_StubCopyHallucinatingPrice(),
        image_provider=nano_provider,
    )
    assert job_res is not None
    assert job_res["status"] == "COMPLETED"
    assert job_res["result"]["ai_image_url"].startswith("/storage/products/")

    # Consulta persistida via API (canal WhatsApp exige aprovacao e gera code_hint)
    api_job = seeded_client.get(f"/api/v1/admin/website/jobs/{queued['job_id']}").json()
    assert api_job["status"] == "COMPLETED"
    assert api_job["result"]["code_hint"].startswith("APR-")

    # Job iniciado pelo canal Web Admin publica diretamente sem codigo de aprovacao
    with db_manager.session_factory() as db:
        q = RedisJobQueue(fake_redis, seeded_client.app.state.settings)
        queued_web = q.enqueue_ai_pipeline(
            db,
            product_id=prod["id"],
            payload={"style_hint": "hero_white", "source_channel": "web_admin"},
            storage=storage,
        )
    web_job_res = process_next_redis_job(
        db_manager.session_factory,
        redis_client=fake_redis,
        storage=storage,
        settings=seeded_client.app.state.settings,
        vision_provider=_StubVision(),
        copy_provider=_StubCopyHallucinatingPrice(),
        image_provider=nano_provider,
    )
    assert web_job_res is not None
    assert web_job_res["result"]["workflow_status"] == "PUBLISHED"
    assert web_job_res["result"]["code_hint"] is None

    # Simula produto ja PUBLISHED tentando nova geracao com falha no provedor de imagem:
    # produto deve continuar PUBLISHED intacto, enquanto a versao nova e o job ficam FAILED.
    with db_manager.session_factory() as db:
        p_row = db.get(Product, prod["id"])
        p_row.workflow_status = "PUBLISHED"
        db.commit()
        q = RedisJobQueue(fake_redis, seeded_client.app.state.settings)
        failing_job = q.enqueue_ai_pipeline(
            db,
            product_id=prod["id"],
            payload={"style_hint": "clean_studio"},
            storage=storage,
        )

    class _FailingImageProvider:
        provider_name = "failing"

        def generate_product_studio_image(self, **kwargs: Any) -> GeneratedImageResult:
            raise RuntimeError("Timeout upstream Nano Banana")

    failed_res = process_next_redis_job(
        db_manager.session_factory,
        redis_client=fake_redis,
        storage=storage,
        settings=seeded_client.app.state.settings,
        vision_provider=_StubVision(),
        copy_provider=_StubCopyHallucinatingPrice(),
        image_provider=_FailingImageProvider(),
    )
    assert failed_res is not None
    assert failed_res["status"] == "FAILED"
    assert "Timeout upstream Nano Banana" in (failed_res["error_message"] or "")

    with db_manager.session_factory() as db:
        p_after = db.get(Product, prod["id"])
        assert p_after.workflow_status == "PUBLISHED"
        latest_ver = (
            db.query(ProductVersion)
            .filter(ProductVersion.product_id == prod["id"])
            .order_by(ProductVersion.id.desc())
            .first()
        )
        assert latest_ver is not None and latest_ver.state == "FAILED"
        assert (
            db.query(AuditLog)
            .filter(AuditLog.action == "product.ai_pipeline_failed")
            .first()
            is not None
        )


def test_ai_generate_endpoint_validates_image_and_missing_api_key(
    seeded_client: TestClient,
) -> None:
    """Endpoint rejeita produto sem imagem (422) e falha explícito sem GOOGLE_API_KEY."""
    assert login_admin_with_2fa(seeded_client).status_code == 200
    cat_id = seeded_client.post(
        "/api/v1/admin/website/categories", json={"name": "Teste Validacao"}
    ).json()["id"]
    prod = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Produto Sem Foto",
            "sku": "SEM-IMG-01",
            "category_id": cat_id,
            "price": "59.90",
            "quantity_available": 3,
            "description": "Item para testar validacao.",
        },
    ).json()

    no_img = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-generate",
        json={"run_inline": True},
    )
    assert no_img.status_code == 422

    # Sobe imagem original e dispara sem GOOGLE_API_KEY: nunca fabrica imagem falsa
    seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/images",
        files={"file": ("raw.png", _png_bytes(b"raw2"), "image/png")},
        data={"role": "original", "is_primary": "true"},
    )
    no_key = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-generate",
        json={"run_inline": True},
    )
    assert no_key.status_code == 500
    assert no_key.json()["error"]["code"] == "CONFIGURATION_ERROR"

    jobs = seeded_client.get(
        f"/api/v1/admin/website/jobs?product_id={prod['id']}"
    ).json()["items"]
    assert len(jobs) == 1
    assert jobs[0]["status"] == "FAILED"
