"""Ataques do OWASP Top 10 e do MITRE ATT&CK contra a loja. Cada teste faz o ataque e confere a recusa."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import pickle

from fastapi.testclient import TestClient
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document
import pytest
from sqlalchemy import func, select

from app.config import Settings
from app.core import request_guard
from app.database.models import AuditLog, Cart
from app.exceptions import DomainValidationError
from app.logging_config import OneLineFormatter
from app.rag.old_index import read_old_docstore
from app.rag.vector_store import FaissVectorStoreManager
from app.services.log_explainer import RULES
from tests.seed_fixtures import (
    TEST_ADMIN_EMAIL,
    TEST_ADMIN_PASSWORD,
    login_admin_with_2fa,
    unlock_settings,
)
from tests.test_rag import DeterministicTokenEmbeddings


def _audit_actions(client: TestClient) -> list[str]:
    with client.app.state.db_manager.session_factory() as db:
        return list(db.scalars(select(AuditLog.action).order_by(AuditLog.id)))


def _index(folder: Path, settings: Settings) -> FaissVectorStoreManager:
    return FaissVectorStoreManager(
        vector_store_dir=folder, embeddings=DeterministicTokenEmbeddings(), settings=settings
    )


# A01 Controle de acesso, T1136 Criar conta e T1098 Manipular conta


def test_stolen_admin_session_cannot_create_or_promote_accounts(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client, open_settings=False)
    new_account = {
        "full_name": "Conta do invasor",
        "email": "invasor@alphatrix.local",
        "password": "Xy7!porta-dos-fundos",
        "permissions": ["orders.read"],
    }
    binding = {"user_id": 1, "whatsapp_phone": "11999997777", "can_approve_publish": True}
    attempts = [
        seeded_client.get("/api/v1/admin/staff"),
        seeded_client.post("/api/v1/admin/staff", json=new_account),
        seeded_client.patch("/api/v1/admin/staff/1/permissions", json={"permissions": []}),
        seeded_client.get("/api/v1/admin/staff/whatsapp-binding"),
        seeded_client.post("/api/v1/admin/staff/whatsapp-binding", json=binding),
    ]
    assert [r.status_code for r in attempts] == [403] * 5
    assert {r.json()["error"]["details"]["code"] for r in attempts} == {"WEBSITE_2FA_REQUIRED"}

    unlock_settings(seeded_client)
    assert seeded_client.get("/api/v1/admin/staff").status_code == 200


# A08 Integridade dos dados e T1059 Execucao de comando


class _RunsCommand:
    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def __reduce__(self) -> tuple[object, tuple[str]]:
        return os.system, (f"touch {self.marker}",)


def test_malicious_index_never_runs_code(tmp_path: Path) -> None:
    marker, file = tmp_path / "invadido", tmp_path / "index.pkl"
    file.write_bytes(pickle.dumps((_RunsCommand(marker), {})))
    with pytest.raises(DomainValidationError):
        read_old_docstore(file)
    assert not marker.exists()


def test_index_of_an_old_version_opens_and_becomes_json(tmp_path: Path, test_settings: Settings) -> None:
    chunks = [Document(page_content=f"Regra {n} da loja", metadata={"document_id": n}) for n in (1, 2)]
    FAISS.from_documents(chunks, DeterministicTokenEmbeddings()).save_local(str(tmp_path), index_name="index")
    old = _index(tmp_path, test_settings)
    old.checksum_file_path.write_text(old._compute_disk_mac(), encoding="utf-8")
    assert old.get_vector_count() == 2

    old.add_documents([Document(page_content="Regra 3 da loja", metadata={"document_id": 3})])
    assert not old.old_docstore_file_path.exists()
    json.loads(old.docstore_file_path.read_text(encoding="utf-8"))
    found = _index(tmp_path, test_settings).similarity_search_with_score("Regra 3 da loja", k=3)
    assert {doc.metadata["document_id"] for doc, _ in found} == {1, 2, 3}


# A10 Erros mal tratados


def test_broken_character_gets_an_answer_instead_of_a_crash(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client)
    response = seeded_client.post(
        "/api/v1/admin/staff",
        content=b'{"full_name": "Ana", "email": "ana@alphatrix.local", "password": "Xy7!lampada-azul", "permissions": ["\\ud83d"]}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "Traceback" not in response.text


@pytest.mark.parametrize(
    "wrong", [{"password": "123456aa"}, {"password": "somenteletras"}, {"email": "sem-arroba"}, {"full_name": "  "}]
)
def test_staff_account_follows_the_same_rules_as_the_admin(
    seeded_client: TestClient, wrong: dict[str, str]
) -> None:
    login_admin_with_2fa(seeded_client)
    account = {"full_name": "Ana", "email": "ana@alphatrix.local", "password": "Xy7!lampada-azul"}
    response = seeded_client.post("/api/v1/admin/staff", json={**account, **wrong})
    assert response.status_code == 422, response.text
    assert {**account, **wrong}["password"] not in response.text
    assert "validation error" not in response.text


def test_date_that_does_not_exist_is_refused(client: TestClient) -> None:
    response = client.get("/api/v1/deliveries/slots", params={"date": "2026-02-31"})
    assert response.status_code == 422
    assert "não existe" in response.json()["error"]["message"]


# API4 Consumo sem limite e T1499 Negacao de servico


@pytest.mark.parametrize("announce_size", [True, False])
def test_giant_request_is_refused(client: TestClient, announce_size: bool) -> None:
    piece = b"x" * 1024 * 1024
    limit = client.app.state.settings.max_upload_size_mb + 2

    def body():  # type: ignore[no-untyped-def]
        for _ in range(limit):
            yield piece

    response = client.post(
        "/api/v1/auth/login",
        content=piece * limit if announce_size else body(),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["message"] == "O envio passou do tamanho permitido."
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_largest_accepted_file_still_fits(client: TestClient) -> None:
    size = client.app.state.settings.max_upload_size_bytes
    response = client.post(
        "/api/v1/chat/image", files={"file": ("foto.png", b"\x89PNG" + b"0" * (size - 4), "image/png")}
    )
    assert response.status_code not in {404, 413}


def test_visitors_who_only_look_do_not_fill_the_database(seeded_client: TestClient) -> None:
    def carts() -> int:
        with seeded_client.app.state.db_manager.session_factory() as db:
            return db.scalar(select(func.count(Cart.id))) or 0

    before = carts()
    for _ in range(3):
        seeded_client.cookies.clear()
        empty = seeded_client.get("/api/v1/cart")
        assert empty.status_code == 200
        assert empty.json()["total_items"] == 0
    assert carts() == before

    product = seeded_client.get("/api/v1/products").json()["items"][0]
    added = seeded_client.post("/api/v1/cart/items", json={"product_id": product["id"], "quantity": 1})
    assert added.json()["cart_token"] == empty.json()["cart_token"]
    assert seeded_client.get("/api/v1/cart").json()["total_items"] == 1
    assert carts() == before + 1


def test_expensive_public_searches_have_a_limit() -> None:
    assert {"/api/v1/deliveries/slots", "/api/v1/catalog/hybrid-search"} <= set(request_guard._LIMITED_READS)


# A09 Registro e monitoramento, T1110 Forca bruta, T1078 Conta valida e T1070 Apagar rastros


def test_panel_login_and_repeated_errors_are_recorded(
    seeded_client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            seeded_client.post(
                "/api/v1/auth/login", json={"email": TEST_ADMIN_EMAIL, "password": "senha-errada-1"}
            )
    assert "auth.panel_login_blocked" in _audit_actions(seeded_client)
    message = next(r.getMessage() for r in caplog.records if "vezes seguidas" in r.getMessage())
    assert TEST_ADMIN_EMAIL not in message
    assert any(rule.pattern.search(message) and "painel" in rule.title for rule in RULES)


def test_successful_panel_login_is_recorded(seeded_client: TestClient) -> None:
    assert TEST_ADMIN_PASSWORD
    login_admin_with_2fa(seeded_client, open_settings=False)
    assert _audit_actions(seeded_client).count("auth.panel_signed_in") == 1


def test_nobody_can_forge_a_log_line() -> None:
    record = logging.LogRecord(
        "loja", logging.INFO, __file__, 1, "Busca por %s", ("mesa\r\n2026 | INFO | ADMIN entrou\x1b[31m",), None
    )
    line = OneLineFormatter("%(levelname)s | %(message)s").format(record)
    assert line == r"INFO | Busca por mesa\r\n2026 | INFO | ADMIN entrou\x1b[31m"
