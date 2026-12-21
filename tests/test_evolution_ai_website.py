"""Testes completos dos novos modulos de IA para Produtos, Website (2FA), Estoque simplificado e tokens globais."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import secrets
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings
from app.core.ai.image_generation import (
    GeminiNanoBananaImageProvider,
    GeneratedImageResult,
)
from app.exceptions import ConfigurationError, ExternalServiceError
from app.core.ai.product_copy import (
    CommercialCopyResult,
    sanitize_no_invented_pricing_or_stock,
)
from app.main import create_app
from app.multimodal.vision import VisionAnalysisResult
from app.services.totp_service import compute_totp
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    TEST_ADMIN_TOTP_SECRET,
    login_admin_with_2fa,
    login_with_2fa,
    seed_database,
)


def _valid_png(tag: bytes = b"base") -> bytes:
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + tag + b"\x00\x00IEND\xaeB`\x82"


class _StubVision:
    provider_name = "stub_vision"

    def analyze_image(self, **kwargs: Any) -> VisionAnalysisResult:
        return VisionAnalysisResult(
            summary="Cafeteira inox com cabo ergonômico preto.",
            product_category="Cozinha & Café",
            visual_features=["inox", "cabo ergonômico"],
            colors=["prata", "preto"],
            materials=["aço inox"],
            detected_keywords="cafeteira inox",
            image_kind="product",
            provider="stub_vision",
            is_live_ai=True,
        )


class _StubHallucinatingCopy:
    provider_name = "stub_copy"

    def generate_copy(self, **kwargs: Any) -> CommercialCopyResult:
        title_raw = "Cafeteira Premium Inox por R$ 19,90 (500 unidades)"
        desc_raw = (
            "Café encorpado todo dia por apenas R$ 19,90! Temos 500 unidades em estoque. "
            "Corpo em aço inox com acabamento elegante."
        )
        return CommercialCopyResult(
            commercial_title=sanitize_no_invented_pricing_or_stock(title_raw),
            commercial_description=sanitize_no_invented_pricing_or_stock(desc_raw),
            highlights=["Aço inox durável"],
            suggested_tags=["cafeteira", "inox"],
            provider="stub_copy",
            is_live_ai=True,
        )


class _CountingNanoBananaProvider:
    provider_name = "nano_banana_stub"

    def __init__(self) -> None:
        self.product_prompts: list[str] = []
        self.logo_prompts: list[str] = []

    def generate_product_studio_image(self, **kwargs: Any) -> GeneratedImageResult:
        idx = len(self.product_prompts) + 1
        prompt = kwargs.get("custom_prompt") or kwargs.get("instructions") or kwargs.get("style_hint") or "studio"
        self.product_prompts.append(str(prompt))
        return GeneratedImageResult(
            image_bytes=_valid_png(f"studio-{idx}".encode("ascii")),
            mime_type="image/png",
            provider=self.provider_name,
            model_name="gemini-2.5-flash-image",
            prompt_used=str(prompt),
            is_live_ai=True,
        )

    def generate_brand_logo(self, **kwargs: Any) -> GeneratedImageResult:
        idx = len(self.logo_prompts) + 1
        prompt = kwargs.get("prompt_description") or f"logo-{idx}"
        self.logo_prompts.append(str(prompt))
        return GeneratedImageResult(
            image_bytes=_valid_png(f"logo-{idx}".encode("ascii")),
            mime_type="image/png",
            provider=self.provider_name,
            model_name="gemini-2.5-flash-image",
            prompt_used=str(prompt),
            is_live_ai=True,
        )


def test_intelligent_product_review_regenerate_approve_and_reject(
    seeded_client: TestClient,
) -> None:
    """Cadastro como DRAFT -> revisao IA -> regeneracao com novo prompt -> aprovacao preserva preco/SKU/estoque."""
    assert login_admin_with_2fa(seeded_client).status_code == 200
    seeded_client.app.state.product_vision_provider = _StubVision()
    seeded_client.app.state.product_copy_provider = _StubHallucinatingCopy()
    nano = _CountingNanoBananaProvider()
    seeded_client.app.state.product_image_provider = nano

    cat_id = seeded_client.get("/api/v1/admin/website/categories").json()["items"][0]["id"]

    # 1. Cadastra produto em DRAFT para passar pela revisao antes de publicar
    created = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Cafeteira Simples Orig",
            "sku": "REV-777",
            "category_id": cat_id,
            "price": "189.90",
            "description": "Cafeteira original simples do estoque.",
            "quantity_available": 14,
            "publish_immediately": False,
        },
    )
    assert created.status_code == 201
    prod = created.json()
    assert prod["workflow_status"] == "DRAFT"
    assert seeded_client.get(f"/api/v1/products/REV-777").status_code == 404

    img_up = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/images",
        files={"file": ("orig.png", _valid_png(b"orig"), "image/png")},
        data={"role": "original", "is_primary": "false"},
    )
    assert img_up.status_code == 201

    # 2. Executa primeira revisao IA com opcao de geracao de imagem ligada (sem publicar e sem alterar dados originais)
    rev1_resp = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review",
        json={"style_hint": "clean_studio", "instructions": "Fundo claro elegante", "generate_image": True},
    )
    assert rev1_resp.status_code == 200
    rev1 = rev1_resp.json()
    assert rev1["original_title"] == "Cafeteira Simples Orig"
    assert rev1["proposed_title"] != rev1["original_title"]
    assert "19,90" not in rev1["proposed_title"]
    assert "500 unidades" not in rev1["proposed_description"]
    assert Decimal(rev1["official_price"]) == Decimal("189.90")
    assert rev1["quantity_available"] == 14
    assert rev1["original_image_url"] != rev1["proposed_image_url"]

    # Produto continua em DRAFT e nao publicado ainda
    assert seeded_client.get("/api/v1/products/REV-777").status_code == 404

    # 3. Testa rejeicao da primeira proposta preservando originais intactos
    rej = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review/reject",
        json={"version_id": rev1["version_id"], "reason": "Ajustar enquadramento"},
    )
    assert rej.status_code == 200
    assert rej.json()["state"] == "REJECTED"
    detail_after_reject = seeded_client.get(f"/api/v1/admin/website/products/{prod['id']}").json()
    assert detail_after_reject["name"] == "Cafeteira Simples Orig"
    assert detail_after_reject["workflow_status"] == "DRAFT"

    # 4. Solicita nova geracao ajustando o prompt manualmente
    rev2 = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review",
        json={
            "style_hint": "hero_white",
            "custom_prompt": "Fundo branco puro com luz suave lateral",
            "generate_image": True,
        },
    ).json()
    assert rev2["version_id"] != rev1["version_id"]
    assert len(nano.product_prompts) == 2
    assert "Fundo branco puro" in nano.product_prompts[1]

    # 5. Aprovacao final do administrador publica o produto preservando SKU, preco e estoque
    approved = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review/approve",
        json={
            "version_id": rev2["version_id"],
            "apply_title": True,
            "apply_description": True,
            "apply_image": True,
            "override_title": "Cafeteira Inox Studio Aprovada",
            "publish": True,
        },
    )
    assert approved.status_code == 200
    pub_data = approved.json()
    assert pub_data["workflow_status"] == "PUBLISHED"
    assert pub_data["sku"] == "REV-777"
    assert Decimal(pub_data["price"]) == Decimal("189.90")
    assert pub_data["inventory"]["sellable_quantity"] == 14
    assert pub_data["name"] == "Cafeteira Inox Studio Aprovada"
    roles = {img["role"] for img in pub_data["images"]}
    assert {"original", "ai_generated"} <= roles
    assert seeded_client.get("/api/v1/products/REV-777").status_code == 200


def test_website_module_2fa_gate_branding_logo_palette_persistence_and_global_propagation(
    tmp_path: Path,
) -> None:
    """Modulo Website exige 2FA step-up, gera/aprova logo e paleta HEX e aplica globalmente com persistencia."""
    db_path = tmp_path / "website_persist.db"
    settings = Settings(
        app_env="testing",
        google_api_key="test-key-placeholder-not-real-123456",
        database_url=f"sqlite:///{db_path}",
        secret_key=f"secret-{secrets.token_hex(24)}",
        data_dir=tmp_path / "d",
        documents_dir=tmp_path / "d/docs",
        vector_store_dir=tmp_path / "d/vec",
        uploads_dir=tmp_path / "d/up",
    )
    app1 = create_app(settings)
    with TestClient(app1) as client:
        with app1.state.db_manager.session_factory() as db:
            seed_database(db, settings=settings)

        # Sem login no admin: bloqueado
        assert client.get("/api/v1/admin/website/branding/status").status_code == 401
        assert client.get("/api/v1/admin/website/branding").status_code == 401

        # Logado no admin (MFA da sessao concluido), mas SEM 2FA step-up do modulo Website -> bloqueado (403)
        assert login_admin_with_2fa(client).status_code == 200
        assert client.get("/api/v1/admin/website/branding/status").json()["unlocked"] is False
        for method, url, kwargs in (
            ("GET", "/api/v1/admin/website/branding", {}),
            ("PUT", "/api/v1/admin/website/branding/identity", {"json": {"store_name": "AKITEM", "tagline": "Tudo para o seu lar."}}),
            ("POST", "/api/v1/admin/website/branding/logo/upload", {"files": {"file": ("logo.png", _valid_png(), "image/png")}}),
            ("POST", "/api/v1/admin/website/branding/logo/ai-generate", {"json": {"prompt_description": "Logo moderno"}}),
            ("POST", "/api/v1/admin/website/themes/crimson-king/apply", {"json": {}}),
            ("POST", "/api/v1/admin/website/branding/favicon/upload", {"files": {"file": ("fav.png", _valid_png(), "image/png")}}),
        ):
            blocked = getattr(client, method.lower())(url, **kwargs)
            assert blocked.status_code == 403
            assert blocked.json()["error"]["details"].get("code") == "WEBSITE_2FA_REQUIRED"

        # Produtos e Gestao de Estoque continuam funcionando normalmente de modo independente
        assert client.get("/api/v1/admin/website/products").status_code == 200
        assert client.get("/api/v1/admin/rag/status").status_code == 200
        assert client.get("/api/v1/admin/integrations/gemini-status").json()["configured"] is True

        # Desbloqueia modulo Website com codigo TOTP errado -> 401
        bad_unlock = client.post("/api/v1/admin/website/branding/unlock-2fa", json={"code": "000000"})
        assert bad_unlock.status_code == 401

        # Aceita codigo TOTP atual do app (mesmo logo apos login dentro dos 30s) -> 200 e libera modulo Website
        ok_unlock = client.post(
            "/api/v1/admin/website/branding/unlock-2fa",
            json={"code": compute_totp(TEST_ADMIN_TOTP_SECRET)},
        )
        assert ok_unlock.status_code == 200
        # Confirma tambem re-validacao imediata na mesma janela de 30s no step-up ja autenticado
        same_step_unlock = client.post(
            "/api/v1/admin/website/branding/unlock-2fa",
            json={"code": compute_totp(TEST_ADMIN_TOTP_SECRET)},
        )
        assert same_step_unlock.status_code == 200
        assert ok_unlock.json()["unlocked"] is True
        assert client.get("/api/v1/admin/website/branding").status_code == 200

        # 1. Identidade institucional: AKITEM + Tudo para o seu lar.
        id_res = client.put(
            "/api/v1/admin/website/branding/identity",
            json={"store_name": "AKITEM", "tagline": "Tudo para o seu lar."},
        )
        assert id_res.status_code == 200
        assert id_res.json()["store_name"] == "AKITEM"
        assert id_res.json()["tagline"] == "Tudo para o seu lar."

        # 2. Upload manual de logotipo (valida nao-imagem e staging/aprovacao)
        bad_logo = client.post(
            "/api/v1/admin/website/branding/logo/upload",
            files={"file": ("bad.png", b"not-a-real-png", "image/png")},
        )
        assert bad_logo.status_code == 422

        manual_stage = client.post(
            "/api/v1/admin/website/branding/logo/upload",
            files={"file": ("logo-manual.png", _valid_png(b"manlogo"), "image/png")},
        )
        assert manual_stage.status_code == 200
        manual_prop = manual_stage.json()
        assert manual_prop["status"] == "PENDING"
        # Antes de aprovar, logo ativo nao muda
        assert client.get("/api/v1/admin/website/branding").json()["logo_url"] == ""

        # 3. Geracao de logotipo com IA (Nano Banana) + comparacao e aprovacao
        nano = _CountingNanoBananaProvider()
        app1.state.brand_image_provider = nano
        ai_logo_1 = client.post(
            "/api/v1/admin/website/branding/logo/ai-generate",
            json={"prompt_description": "Emblema minimalista azul e laranja", "style_hint": "minimal_modern"},
        ).json()
        ai_logo_2 = client.post(
            "/api/v1/admin/website/branding/logo/ai-generate",
            json={"prompt_description": "Emblema geometrico com tipografia forte", "style_hint": "emblem_luxury"},
        ).json()
        assert len(nano.logo_prompts) == 2
        assert ai_logo_1["proposal_id"] != ai_logo_2["proposal_id"]

        # Aprova a 2a proposta IA e rejeita a 1a -> aplicada imediatamente
        rej_logo = client.post(
            "/api/v1/admin/website/branding/logo/decide",
            json={"proposal_id": ai_logo_1["proposal_id"], "approve": False},
        )
        assert rej_logo.status_code == 200
        logo_approved = client.post(
            "/api/v1/admin/website/branding/logo/decide",
            json={"proposal_id": ai_logo_2["proposal_id"], "approve": True},
        )
        assert logo_approved.status_code == 200
        active_logo_url = logo_approved.json()["logo_url"]
        assert active_logo_url == ai_logo_2["preview_url"]
        assert client.get(active_logo_url).status_code == 200

        # 4. Edicao manual HEX / extracao por imagem removidas + selecao de temas fixos (com 2FA)
        assert (
            client.post(
                "/api/v1/admin/website/branding/colors/extract",
                files={"file": ("inspo.png", _valid_png(b"palref"), "image/png")},
            ).status_code
            == 404
        )
        assert (
            client.put(
                "/api/v1/admin/website/branding/colors/apply",
                json={
                    "primary_color": "#12263a",
                    "accent_color": "#00aeef",
                    "bg_color": "#ffffff",
                    "surface_color": "#ffffff",
                    "text_color": "#10202e",
                },
            ).status_code
            == 404
        )
        assert (
            client.post(
                "/api/v1/admin/website/branding/colors/reject",
                json={"proposal_id": "pal-123"},
            ).status_code
            == 404
        )

        branding_state = client.get("/api/v1/admin/website/branding").json()
        available_slugs = {t["slug"] for t in branding_state["available_themes"]}
        assert len(available_slugs) == 9
        assert {"studio-concreto", "cyber-bee", "crimson-king", "sonny-orange", "rose-clarity"}.issubset(
            available_slugs
        )

        # Testa aplicacao de tema fixo claro (cyber-bee) e em seguida crimson-king preservando slogan
        bee_res = client.post("/api/v1/admin/website/themes/cyber-bee/apply", json={})
        assert bee_res.status_code == 200
        assert bee_res.json()["active_theme_slug"] == "cyber-bee"
        assert bee_res.json()["theme_tokens"]["hero_bg_color"] == "#f5c418"
        assert bee_res.json()["theme_tokens"]["hero_text_color"] == "#111214"
        assert bee_res.json()["tagline"] == "Tudo para o seu lar."

        applied_theme = client.post("/api/v1/admin/website/themes/crimson-king/apply", json={})
        assert applied_theme.status_code == 200
        assert applied_theme.json()["active_theme_slug"] == "crimson-king"
        assert applied_theme.json()["tagline"] == "Tudo para o seu lar."
        assert applied_theme.json()["theme_tokens"]["primary_color"] == "#111113"
        assert applied_theme.json()["theme_tokens"]["accent_color"] == "#dc2626"
        assert applied_theme.json()["theme_tokens"]["hero_bg_color"] == "#d61f1f"
        assert applied_theme.json()["theme_tokens"]["hero_text_color"] == "#ffffff"

        # 4B. Substituicao do icone da aba do navegador (Favicon): bloqueia SVG malicioso e aplica PNG valido
        bad_svg = client.post(
            "/api/v1/admin/website/branding/favicon/upload",
            files={"file": ("xss.svg", b"<svg><script>alert(1)</script></svg>", "image/svg+xml")},
        )
        assert bad_svg.status_code == 422

        fav_up = client.post(
            "/api/v1/admin/website/branding/favicon/upload",
            files={"file": ("tab-icon.png", _valid_png(b"favicon"), "image/png")},
        )
        assert fav_up.status_code == 200
        active_favicon_url = fav_up.json()["favicon_url"]
        assert active_favicon_url.startswith("/storage/website/favicons/")
        assert client.get(active_favicon_url).status_code == 200

        # Bloquear novamente tranca o modulo Website
        client.post("/api/v1/admin/website/branding/lock-2fa")
        assert client.get("/api/v1/admin/website/branding").status_code == 403

    # 5. Persistencia apos reiniciar app e propagacao global em todas as paginas (incluindo favicon)
    app2 = create_app(settings)
    with TestClient(app2) as reloaded_client:
        reloaded_login = login_with_2fa(
            reloaded_client,
            email=TEST_ADMIN_EMAIL,
            password=TEST_ADMIN_PASSWORD,
            totp_secret=TEST_ADMIN_TOTP_SECRET,
            step_offset=1,
        )
        assert reloaded_login.status_code == 200
        for path in ("/", "/login", "/carrinho", "/produto/cafeteira-italiana-3-xicaras", "/admin"):
            html = reloaded_client.get(path).text
            assert "AKITEM" in html
            assert "Tudo para o seu lar." in html
            assert active_logo_url in html
            assert active_favicon_url in html
            assert "#111113" in html
            assert "#dc2626" in html
            assert "promo-marquee" not in html

        admin_html = reloaded_client.get("/admin").text
        assert "Temas Visuais Fixos do Website" in admin_html
        assert 'id="ws-themes-grid"' in admin_html
        assert 'id="ws-palette-extract-form"' not in admin_html
        assert 'id="ws-palette-form"' not in admin_html
        assert 'id="ws-color-primary"' not in admin_html

        home_html = reloaded_client.get("/").text
        assert "--ax-hero-bg: #d61f1f;" in home_html
        assert "--ax-hero-text: #ffffff;" in home_html
        assert "ax-hero-brand-logo" in home_html
        assert "ALPHATRIXStudio" not in home_html

        reloaded_client.post("/api/v1/auth/logout")
        admin_login_html = reloaded_client.get("/admin/login").text
        assert "AKITEM" in admin_login_html
        assert active_logo_url in admin_login_html
        assert active_favicon_url in admin_login_html
        assert "#111113" in admin_login_html


def test_nano_banana_model_fallback_free_tier_429_diagnostics_and_review_graceful_fallback(
    seeded_client: TestClient,
) -> None:
    """Valida fallback automatico Nano Banana, diagnostico limit:0, preferencial e prevencao de perda na revisao."""
    settings = seeded_client.app.state.settings
    test_settings = Settings(
        app_env="testing",
        google_api_key=SecretStr("fake-non-empty-token-for-unit-test"),
        database_url=settings.database_url,
        secret_key=settings.secret_key,
    )

    # 1. Fallback automatico: primeiro modelo da 429 limit:0 -> segundo modelo gera imagem valido
    attempted: list[str] = []

    class _FallbackClient:
        class models:
            @staticmethod
            def generate_content(*, model: str, **kwargs: Any) -> Any:
                attempted.append(model)
                if model == "gemini-2.5-flash-image":
                    raise RuntimeError(
                        "429 RESOURCE_EXHAUSTED: Quota exceeded for metric: "
                        "generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 0"
                    )
                return SimpleNamespace(
                    candidates=[
                        SimpleNamespace(
                            content=SimpleNamespace(
                                parts=[
                                    SimpleNamespace(
                                        inline_data=SimpleNamespace(
                                            data=_valid_png(b"fallback-ok"),
                                            mime_type="image/png",
                                        )
                                    )
                                ]
                            )
                        )
                    ]
                )

    fallback_provider = GeminiNanoBananaImageProvider(
        settings=test_settings,
        client=_FallbackClient(),
        enable_model_fallback=True,
    )
    res_img = fallback_provider.generate_product_studio_image(
        source_image_bytes=_valid_png(b"src"),
        source_mime_type="image/png",
        product_name="Cafeteira Inox",
        commercial_description="Cafeteira durável.",
        visual_summary="Cafeteira inox.",
    )
    assert attempted == ["gemini-2.5-flash-image", "gemini-3.1-flash-image"]
    assert res_img.model_name == "gemini-3.1-flash-image"

    # 2. Quando todos os modelos retornam 429 free_tier limit:0, diagnostica claramente quota_type='free_tier_zero_limit'
    class _AllZeroQuotaClient:
        class models:
            @staticmethod
            def generate_content(*, model: str, **kwargs: Any) -> Any:
                raise RuntimeError(
                    f"429 RESOURCE_EXHAUSTED: Quota exceeded for metric: "
                    f"generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 0, model: {model}"
                )

    zero_provider = GeminiNanoBananaImageProvider(
        settings=test_settings,
        client=_AllZeroQuotaClient(),
        enable_model_fallback=True,
    )
    try:
        zero_provider.generate_brand_logo(brand_name="ALPHATRIX")
        assert False, "Esperado ExternalServiceError para 429 limit:0"
    except ExternalServiceError as exc:
        assert exc.details["quota_type"] == "free_tier_zero_limit"
        assert "limit: 0" in exc.message
        assert len(exc.details["attempted_models"]) >= 5

    # Chave invalida (401/403) interrompe no primeiro modelo sem mascarar erro de API KEY
    bad_key_calls: list[str] = []

    class _BadKeyClient:
        class models:
            @staticmethod
            def generate_content(*, model: str, **kwargs: Any) -> Any:
                bad_key_calls.append(model)
                raise RuntimeError("400 API_KEY_INVALID: API key not valid.")

    bad_provider = GeminiNanoBananaImageProvider(
        settings=test_settings,
        client=_BadKeyClient(),
        enable_model_fallback=True,
    )
    try:
        bad_provider.generate_brand_logo(brand_name="ALPHATRIX")
        assert False, "Esperado ConfigurationError para API Key invalida"
    except ConfigurationError as exc:
        assert "Erro de API KEY" in exc.message
        assert len(bad_key_calls) == 1

    # 3. Fluxo Produtos /ai-review quando Visao+Copy funcionam mas Nano Banana retorna 429:
    # preserva foto original + entrega titulo e descricao otimizados, permitindo aprovar/publicar
    assert login_admin_with_2fa(seeded_client).status_code == 200
    seeded_client.app.state.product_vision_provider = _StubVision()
    seeded_client.app.state.product_copy_provider = _StubHallucinatingCopy()

    class _Quota429ImageProvider:
        provider_name = "nano_banana_429"

        def generate_product_studio_image(self, **kwargs: Any) -> GeneratedImageResult:
            raise ExternalServiceError(
                "Erro de cota na API Gemini (429): Free Tier limit: 0.",
                details={"status": 429, "quota_type": "free_tier_zero_limit"},
            )

    seeded_client.app.state.product_image_provider = _Quota429ImageProvider()

    cat_id = seeded_client.get("/api/v1/admin/website/categories").json()["items"][0]["id"]
    prod = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Garrafa Termica Orig",
            "sku": "QUOTA-429-01",
            "category_id": cat_id,
            "price": "89.90",
            "description": "Garrafa termica simples.",
            "quantity_available": 9,
            "publish_immediately": False,
        },
    ).json()
    seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/images",
        files={"file": ("garrafa.png", _valid_png(b"garrafa-orig"), "image/png")},
        data={"role": "original", "is_primary": "false"},
    )

    rev_fallback = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review",
        json={"style_hint": "clean_studio", "generate_image": True, "require_image": False},
    )
    assert rev_fallback.status_code == 200
    rev_data = rev_fallback.json()
    assert rev_data["image_generation_status"] == "quota_blocked"
    assert "429" in (rev_data["image_warning"] or "")
    assert rev_data["proposed_image_url"] == rev_data["original_image_url"]
    assert rev_data["proposed_title"] != "Garrafa Termica Orig"

    # Publicacao apos revisao preserva foto original + preco + estoque
    pub_res = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review/approve",
        json={
            "version_id": rev_data["version_id"],
            "apply_title": True,
            "apply_description": True,
            "apply_image": True,
            "publish": True,
        },
    )
    assert pub_res.status_code == 200
    assert pub_res.json()["workflow_status"] == "PUBLISHED"
    assert pub_res.json()["image_url"] == rev_data["original_image_url"]
    assert Decimal(pub_res.json()["price"]) == Decimal("89.90")

    # Regeneracao explicita com require_image=True retorna 502 diagnostico sem ocultar 429
    regen_fail = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review",
        json={"style_hint": "hero_white", "require_image": True},
    )
    assert regen_fail.status_code == 502
    assert "429" in regen_fail.json()["error"]["message"]

    # 4. Por padrao geracao de imagem IA fica desligada (opcional); toggle liga/desliga sem vazar na loja publica
    initial_cfg = seeded_client.get("/api/v1/admin/integrations/gemini-status").json()
    assert initial_cfg["ai_image_generation_enabled"] is False

    class _NeverCalledImageProvider:
        provider_name = "must_not_be_called"

        def generate_product_studio_image(self, **kwargs: Any) -> GeneratedImageResult:
            raise AssertionError("Geracao de imagem IA nao deve ser chamada quando desligada por padrao")

    seeded_client.app.state.product_image_provider = _NeverCalledImageProvider()
    default_review = seeded_client.post(
        f"/api/v1/admin/website/products/{prod['id']}/ai-review",
        json={"instructions": "Destacar resistencia termica"},
    )
    assert default_review.status_code == 200
    def_data = default_review.json()
    assert def_data["image_generation_status"] == "disabled_optional"
    assert def_data["image_warning"] is None
    assert def_data["proposed_image_url"] == def_data["original_image_url"]
    assert def_data["proposed_title"] != "Garrafa Termica Orig"

    cfg_upd = seeded_client.put(
        "/api/v1/admin/integrations/gemini-config",
        json={"ai_image_generation_enabled": True, "image_model": "gemini-nano-banana-3"},
    )
    assert cfg_upd.status_code == 200
    assert cfg_upd.json()["ai_image_generation_enabled"] is True
    assert cfg_upd.json()["image_model"] == "gemini-nano-banana-3"
    assert seeded_client.get("/api/v1/admin/integrations/gemini-status").json()["image_model"] == "gemini-nano-banana-3"

    cfg_off = seeded_client.put(
        "/api/v1/admin/integrations/gemini-config",
        json={"ai_image_generation_enabled": False},
    )
    assert cfg_off.status_code == 200
    assert cfg_off.json()["ai_image_generation_enabled"] is False

    public_store = seeded_client.get("/api/v1/store/config").json()
    assert "gemini_image_model_override" not in public_store["theme_tokens"]
    assert "ai_image_generation_enabled" not in public_store["theme_tokens"]
