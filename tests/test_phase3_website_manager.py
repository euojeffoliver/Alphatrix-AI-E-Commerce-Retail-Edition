"""Testes da Fase 3 (ALPHATRIX Retail Edition): Website Manager, Vitrine N, Busca Hibrida e Temas."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from app.database.models import ApprovalRequest, Product, User
from app.services import catalog_admin_service
from app.services.hybrid_search_service import HybridSearchService, index_product_embedding
from app.services.totp_service import compute_totp
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_TOTP_SECRET,
    login_admin_with_2fa,
    login_customer_with_2fa,
)


def _minimal_png() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def test_website_manager_crud_variants_images_and_history(seeded_client: TestClient) -> None:
    """Website Manager cria rascunho com variantes/atributos/imagem e registra historico imutavel."""
    # Cliente comum nao acessa Website Manager (403)
    assert login_customer_with_2fa(seeded_client).status_code == 200
    assert seeded_client.get("/api/v1/admin/website/products").status_code == 403
    seeded_client.post("/api/v1/auth/logout")

    assert login_admin_with_2fa(seeded_client).status_code == 200

    # Admin ve aba independente Produtos no painel /admin (sem mistura com Website)
    admin_html = seeded_client.get("/admin").text
    assert 'id="tab-btn-products"' in admin_html
    assert 'id="tab-panel-products"' in admin_html
    assert 'id="tab-btn-website"' in admin_html
    assert 'id="wm-theme-form"' not in admin_html
    assert 'id="wm-store-name"' not in admin_html
    assert 'id="wm-product-form"' in admin_html

    cat_res = seeded_client.post(
        "/api/v1/admin/website/categories",
        json={"name": "Calçados Esportivos", "description": "Linha corrida e treino"},
    )
    assert cat_res.status_code == 201
    cat_id = cat_res.json()["id"]

    prod_res = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Tênis Runner Pro",
            "sku": "TEN-001",
            "category_id": cat_id,
            "price": "249.90",
            "description": "Tênis leve com amortecimento para corrida diária.",
            "quantity_available": 8,
            "attributes": [
                {"key": "cor", "value": "Preto"},
                {"key": "material", "value": "Malha respirável"},
            ],
            "variants": [
                {"sku": "TEN-001-40", "title": "Preto / 40", "stock_available": 3},
                {"sku": "TEN-001-42", "title": "Preto / 42", "stock_available": 5, "price_override": "259.90"},
            ],
        },
    )
    assert prod_res.status_code == 201
    created = prod_res.json()
    prod_id = created["id"]
    # Adicao direta via painel Web Admin publica imediatamente no catalogo e estoque
    assert created["workflow_status"] == "PUBLISHED"
    assert created["has_variants"] is True
    assert len(created["variants"]) == 2
    assert created["inventory"]["sellable_quantity"] == 8

    # Produto publicado diretamente pelo admin aparece na API publica
    pub_skus = {p["sku"] for p in seeded_client.get("/api/v1/products?limit=100").json()["items"]}
    assert "TEN-001" in pub_skus

    # Upload de imagem valida e bloqueio de arquivo invalido
    bad_img = seeded_client.post(
        f"/api/v1/admin/website/products/{prod_id}/images",
        files={"file": ("fake.png", b"not-a-png", "image/png")},
        data={"role": "original", "is_primary": "true"},
    )
    assert bad_img.status_code == 422

    ok_img = seeded_client.post(
        f"/api/v1/admin/website/products/{prod_id}/images",
        files={"file": ("tenis.png", _minimal_png(), "image/png")},
        data={"role": "original", "is_primary": "true"},
    )
    assert ok_img.status_code == 201
    img_url = ok_img.json()["public_url"]
    assert img_url.startswith("/storage/products/")
    assert seeded_client.get(img_url).status_code == 200
    assert seeded_client.get("/storage/../.env").status_code == 404

    # Edicao de preco preserva historico de versoes e ProductPrice
    upd = seeded_client.put(
        f"/api/v1/admin/website/products/{prod_id}",
        json={"price": "279.90", "description": "Tênis Runner Pro versão 2 atualizada."},
    )
    assert upd.status_code == 200
    assert Decimal(upd.json()["price"]) == Decimal("279.90")

    hist = seeded_client.get(f"/api/v1/admin/website/products/{prod_id}/history").json()
    assert len(hist["versions"]) == 2
    assert len(hist["price_history"]) == 2
    assert sum(1 for p in hist["price_history"] if p["is_current"]) == 1
    assert any(log["action"] == "product.updated" for log in hist["audit_logs"])

    # Exclusao logica de outro rascunho
    del_target = seeded_client.post(
        "/api/v1/admin/website/products",
        json={
            "name": "Meia Esportiva",
            "sku": "MEI-001",
            "category_id": cat_id,
            "price": "29.90",
            "description": "Meia de algodão",
            "quantity_available": 10,
        },
    ).json()["id"]
    del_res = seeded_client.delete(f"/api/v1/admin/website/products/{del_target}")
    assert del_res.status_code == 200
    assert del_res.json()["deleted"] is True


def test_whatsapp_only_approval_superseding_and_showcase_limit(seeded_client: TestClient) -> None:
    """Alteracoes iniciadas via WhatsApp exigem aprovacao do gestor via WhatsApp; edicao invalida aprovacao anterior; vitrine respeita limite."""
    assert login_admin_with_2fa(seeded_client).status_code == 200
    cat_id = seeded_client.get("/api/v1/admin/website/categories").json()["items"][0]["id"]

    # Criar via WhatsApp Manager inicia em DRAFT; destacar antes de aprovar deve falhar (422)
    with seeded_client.app.state.db_manager.session_factory() as db:
        admin_user = db.query(User).filter(User.email == TEST_ADMIN_EMAIL).one()
        draft = catalog_admin_service.create_product(
            db,
            name="Luminária Nova",
            sku="LUM-999",
            category_id=cat_id,
            price=Decimal("99.00"),
            description="Luminária em teste via WhatsApp",
            quantity_available=4,
            source_channel="whatsapp_manager",
            actor_user=admin_user,
        )
        draft_id = draft["id"]
        assert draft["workflow_status"] == "DRAFT"

    feat_fail = seeded_client.post(
        f"/api/v1/admin/website/products/{draft_id}/showcase",
        json={"is_featured": True},
    )
    assert feat_fail.status_code == 422

    # Submete para aprovacao (v1)
    sub1 = seeded_client.post(
        f"/api/v1/admin/website/products/{draft_id}/submit-approval",
        json={},
    )
    assert sub1.status_code == 200
    ap1 = sub1.json()
    assert ap1["state"] == "PENDING_APPROVAL"

    # Tentativa de aprovar direto pelo Web Admin e bloqueada (403)
    web_approve = seeded_client.post(
        f"/api/v1/admin/website/approvals/{ap1['approval_id']}/decide",
        json={"approval_code": ap1["approval_code"], "decision": "approve"},
    )
    assert web_approve.status_code == 403

    # Editar produto via WhatsApp apos solicitacao invalida a aprovacao v1 (SUPERSEDED)
    with seeded_client.app.state.db_manager.session_factory() as db:
        admin_user = db.query(User).filter(User.email == TEST_ADMIN_EMAIL).one()
        catalog_admin_service.update_product(
            db,
            draft_id,
            price=Decimal("109.00"),
            source_channel="whatsapp_manager",
            actor_user=admin_user,
        )
        old_ap = db.get(ApprovalRequest, ap1["approval_id"])
        assert old_ap is not None and old_ap.state == "SUPERSEDED"

    # Nova solicitacao (v2) e aprovacao simulada pelo canal WhatsApp do gestor
    ap2 = seeded_client.post(
        f"/api/v1/admin/website/products/{draft_id}/submit-approval",
        json={},
    ).json()
    with seeded_client.app.state.db_manager.session_factory() as db:
        admin_user = db.query(User).filter(User.email == TEST_ADMIN_EMAIL).one()
        approved = catalog_admin_service.process_approval_decision(
            db,
            approval_id=ap2["approval_id"],
            approval_code=ap2["approval_code"],
            decision="approve",
            decision_channel="whatsapp",
            approver_user=admin_user,
        )
        assert approved["workflow_status"] == "PUBLISHED"

    # Apos publicado via WhatsApp, aparece no catalogo publico
    assert seeded_client.get(f"/api/v1/products/LUM-999").status_code == 200

    # Vitrine inicial ja possui limite 10; garante exatamente 10 destacados e bloqueia o 11o
    with seeded_client.app.state.db_manager.session_factory() as db:
        published = db.query(Product).filter(Product.workflow_status == "PUBLISHED", Product.id != draft_id).order_by(Product.id.asc()).all()
        for idx, p in enumerate(published):
            p.is_featured = idx < 10
            p.showcase_position = (idx + 1) if idx < 10 else None
        db.commit()

    limit_block = seeded_client.post(
        f"/api/v1/admin/website/products/{draft_id}/showcase",
        json={"is_featured": True},
    )
    assert limit_block.status_code == 422
    assert "Limite da vitrine atingido (10" in limit_block.json()["error"]["message"]

    # Sem desbloqueio 2FA step-up do modulo Website, configuracao da loja exige 2FA (403)
    blocked_upd = seeded_client.put("/api/v1/admin/store/settings", json={"showcase_limit": 11})
    assert blocked_upd.status_code == 403
    assert blocked_upd.json()["error"]["details"].get("code") == "WEBSITE_2FA_REQUIRED"

    assert (
        seeded_client.post(
            "/api/v1/admin/website/branding/unlock-2fa",
            json={"code": compute_totp(TEST_ADMIN_TOTP_SECRET)},
        ).status_code
        == 200
    )
    # Aumentando o limite para 11 na configuracao da loja, o 11o entra normalmente
    assert seeded_client.put("/api/v1/admin/store/settings", json={"showcase_limit": 11}).status_code == 200
    feat_ok = seeded_client.post(
        f"/api/v1/admin/website/products/{draft_id}/showcase",
        json={"is_featured": True},
    )
    assert feat_ok.status_code == 200
    assert feat_ok.json()["is_featured"] is True


def test_hybrid_search_and_theme_presets_without_duplication(seeded_client: TestClient) -> None:
    """Busca hibrida combina lexical + vetor com revalidacao SQL; temas trocam visual sem alterar fluxo."""
    with seeded_client.app.state.db_manager.session_factory() as db:
        prods = db.query(Product).order_by(Product.id.asc()).all()
        target = prods[0]
        other = prods[1]
        # Vetor semantico ortogonal para testar match vetorial mesmo sem palavra-chave exata
        index_product_embedding(db, product_id=target.id, embed_fn=lambda _txt: [1.0, 0.0, 0.0])
        index_product_embedding(db, product_id=other.id, embed_fn=lambda _txt: [0.0, 1.0, 0.0])

        res = HybridSearchService().search(
            db,
            query="presente elegante de cafe",
            query_vector=[0.98, 0.02, 0.0],
            limit=5,
        )
        assert res["total"] >= 1
        assert res["items"][0]["id"] == target.id
        assert res["match_modes"][target.id] in {"semantic", "hybrid"}

    # Rota publica de busca hibrida valida estoque relacional
    pub_hyb = seeded_client.get("/api/v1/catalog/hybrid-search?q=cafeteira&in_stock_only=true")
    assert pub_hyb.status_code == 200
    assert pub_hyb.json()["total"] >= 1

    # Sistema de temas com 9 presets fixos (exige 2FA step-up ativo do modulo Website)
    assert login_admin_with_2fa(seeded_client).status_code == 200
    themes = seeded_client.get("/api/v1/admin/website/themes").json()["items"]
    assert {t["slug"] for t in themes} == {
        "studio-concreto",
        "cyber-bee",
        "crimson-king",
        "obsidian-studio",
        "sunset-ember",
        "sonny-orange",
        "vortiq-orange",
        "greenade-olive",
        "rose-clarity",
    }

    blocked_theme = seeded_client.post(
        "/api/v1/admin/website/themes/obsidian-studio/apply",
        json={"store_name": "Bypass Attempt", "showcase_limit": 8},
    )
    assert blocked_theme.status_code == 403
    assert (
        seeded_client.post(
            "/api/v1/admin/website/branding/unlock-2fa",
            json={"code": compute_totp(TEST_ADMIN_TOTP_SECRET)},
        ).status_code
        == 200
    )

    applied = seeded_client.post(
        "/api/v1/admin/website/themes/obsidian-studio/apply",
        json={"store_name": "TechStore Retail", "showcase_limit": 8},
    )
    assert applied.status_code == 200
    assert applied.json()["active_theme_slug"] == "obsidian-studio"

    home_html = seeded_client.get("/").text
    assert "TechStore Retail" in home_html
    assert "--ak-blue: #11151d;" in home_html
    assert "--ak-yellow: #2563eb;" in home_html
    assert "--ax-hero-bg: #1f232b;" in home_html
    assert "--ax-hero-text: #f8fafc;" in home_html
    assert "Atendimento TechStore Retail" in home_html
