"""Lista de estoque em PDF: colunas separadas, saldo com reserva e troca da lista antiga."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.agents.base import matching_lines
from app.rag.stock_margin import apply_inventory_safety_buffer
from app.rag.document_loader import load_pdf_documents
from tests.test_rag import build_minimal_pdf, rag_admin_client  # noqa: F401


def table_pdf(rows: list[tuple[str, ...]], xs: tuple[int, ...] = (40, 380, 470)) -> bytes:
    """PDF em que cada celula tem a propria posicao, como sai de um sistema de estoque."""
    ops = []
    for line, row in enumerate(rows):
        for x, cell in zip(xs, row, strict=True):
            if cell:
                text = cell.replace("(", "\\(").replace(")", "\\)")
                ops.append(f"BT /F1 9 Tf {x} {780 - line * 14} Td ({text}) Tj ET")
    stream = "\n".join(ops).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 5 0 R /Resources << /Font << /F1 3 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    body, offsets = b"%PDF-1.4\n", []
    for number, content in enumerate(objects, 1):
        offsets.append(len(body))
        body += b"%d 0 obj\n" % number + content + b"\nendobj\n"
    start = len(body)
    body += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return body + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % start


HEADER = ("NOME", "QTD", "PRECO_VENDA")


def read(tmp_path: Path, content: bytes) -> str:
    path = tmp_path / "lista.pdf"
    path.write_bytes(content)
    pages, _ = load_pdf_documents(
        file_path=path, document_id=1, original_filename="lista.pdf", file_hash="x", category="catalogo"
    )
    return pages[0].page_content


def test_each_product_line_says_what_is_stock_and_what_is_price(tmp_path: Path) -> None:
    text = read(tmp_path, table_pdf([
        HEADER, ("CHAVE CURTA 3 PCS", "6", "23"), ("CAIXA EMB.MASTER 12UN", "16", "43"), ("FITA", "1.200", "1.234,5"),
    ]))
    assert text.splitlines() == [
        "CHAVE CURTA 3 PCS | Estoque: 6 | Preço: R$ 23,00",
        "CAIXA EMB.MASTER 12UN | Estoque: 16 | Preço: R$ 43,00",
        "FITA | Estoque: 1200 | Preço: R$ 1.234,50",
    ]


def test_negative_stock_is_zero_and_missing_cells_are_not_invented(tmp_path: Path) -> None:
    text = read(tmp_path, table_pdf([HEADER, ("DIVERSOS", "-2057,3", "1"), ("SEM SALDO", "", "9,5"), ("SEM PRECO", "4", "")]))
    assert text.splitlines() == [
        "DIVERSOS | Estoque: 0 | Preço: R$ 1,00", "SEM SALDO | Preço: R$ 9,50", "SEM PRECO | Estoque: 4",
    ]


def test_cost_never_enters_the_base_that_answers_the_customer(tmp_path: Path) -> None:
    text = read(tmp_path, table_pdf([("PRODUTO", "ESTOQUE", "PRECO_CUSTO"), ("FITA", "4", "77,31")]))
    assert text == "FITA | Estoque: 4"


def test_pdf_that_is_not_a_list_keeps_its_text(tmp_path: Path) -> None:
    assert "Garantia de 90 dias" in read(tmp_path, build_minimal_pdf(["Garantia de 90 dias"]))
    odd = read(tmp_path, table_pdf([HEADER, ("FITA", "GERAL", "0")]))
    assert odd == "FITA GERAL"


@pytest.mark.parametrize(("line", "shown"), [
    ("CHAVE 3 PCS | Estoque: 6 | Preço: R$ 23,00", "CHAVE 3 PCS | Estoque: 5 | Preço: R$ 23,00"),
    ("JOGO DE FACAS 3PCS VERMELHA 1 40", "JOGO DE FACAS 3PCS VERMELHA 1 40"),
    ("FITA | Estoque: 0", "FITA | Estoque: 0"),
    ("Restam 8 unidades em estoque", "Restam 7 unidades em estoque"),
    ("Atendimento disponível 24 horas", "Atendimento disponível 24 horas"),
])
def test_reserve_changes_only_the_stock(line: str, shown: str) -> None:
    assert apply_inventory_safety_buffer(line) == shown


def test_store_rules_keep_their_numbers() -> None:
    rule = "Quantidade: 2 por cliente"
    assert apply_inventory_safety_buffer(rule, category="politicas") == rule


def test_reply_without_ai_shows_the_product_that_was_asked() -> None:
    excerpt = "FITA | Estoque: 1\nTESOURA MULTIUSO | Estoque: 22\nCOLA | Estoque: 3"
    assert matching_lines(excerpt, "tem tesoura?") == "TESOURA MULTIUSO | Estoque: 22"


def _send(client: TestClient, name: str, content: bytes, **data: str):
    return client.post(
        "/api/v1/admin/documents/upload",
        files={"file": (name, content, "application/pdf")},
        data={"category": "catalogo", **data},
    )


def _found(client: TestClient) -> str:
    results = client.app.state.rag_service.semantic_search(query="tesoura multiuso", k=6).results
    return "\n".join(source.excerpt for source in results)


def test_new_list_replaces_the_old_one_only_when_it_is_ready(rag_admin_client) -> None:  # noqa: F811
    client, _ = rag_admin_client
    old = _send(client, "junho.pdf", table_pdf([HEADER, ("TESOURA MULTIUSO 3 PCS", "23", "13,5")]))
    assert old.status_code == 201
    # O agente recebe por este caminho: o saldo tem 1 a menos e o nome nao muda
    assert _found(client) == "TESOURA MULTIUSO 3 PCS | Estoque: 22 | Preço: R$ 13,50"

    old_id = str(old.json()["id"])
    broken = _send(client, "ruim.pdf", b"%PDF-1.4 quebrado", replaces_document_id=old_id)
    assert broken.status_code == 422
    assert "R$ 13,50" in _found(client)

    new = _send(client, "julho.pdf", table_pdf([HEADER, ("TESOURA MULTIUSO 3 PCS", "9", "15")]), replaces_document_id=old_id)
    assert new.status_code == 201
    assert _found(client) == "TESOURA MULTIUSO 3 PCS | Estoque: 8 | Preço: R$ 15,00"
    assert [doc["original_filename"] for doc in client.get("/api/v1/admin/documents").json()["items"]] == ["julho.pdf"]

    gone = _send(client, "agosto.pdf", table_pdf([HEADER, ("TESOURA", "1", "1")]), replaces_document_id=old_id)
    assert gone.status_code == 404


def test_only_two_categories_and_an_invented_one_hides_nothing(rag_admin_client) -> None:  # noqa: F811
    client, _ = rag_admin_client
    rules = _send(client, "garantia.pdf", build_minimal_pdf(["Garantia: troca de ate 2 unidades em estoque"]), category="manuais")
    assert rules.json()["category"] == "politicas"
    search = client.app.state.rag_service.semantic_search
    assert "2 unidades" in search(query="garantia troca", category="garantia").results[0].excerpt
    assert search(query="garantia troca", category="catalogo").results == []
