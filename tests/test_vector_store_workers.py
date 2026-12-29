"""Dois processos do servidor precisam enxergar o mesmo indice de PDFs."""

from __future__ import annotations

import multiprocessing
from pathlib import Path

import pytest
from langchain_core.documents import Document as Chunk

from app.config import Settings
from app.rag import vector_store
from app.rag.vector_store import FaissVectorStoreManager
from tests.test_rag import DeterministicTokenEmbeddings


def worker(folder: Path, settings: Settings) -> FaissVectorStoreManager:
    """Cada gerenciador tem a propria memoria, como cada processo do servidor."""
    return FaissVectorStoreManager(
        vector_store_dir=folder, embeddings=DeterministicTokenEmbeddings(), settings=settings
    )


def chunk(text: str, document_id: int) -> Chunk:
    return Chunk(page_content=text, metadata={"document_id": document_id})


def texts(manager: FaissVectorStoreManager, query: str) -> list[str]:
    return [doc.page_content for doc, _ in manager.similarity_search_with_score(query, k=10)]


def test_pdf_sent_to_one_worker_reaches_the_other(tmp_path: Path, test_settings: Settings) -> None:
    first, second = worker(tmp_path, test_settings), worker(tmp_path, test_settings)
    first.add_documents([chunk("Troca em 30 dias", 1)])
    assert texts(second, "troca") == ["Troca em 30 dias"]

    first.add_documents([chunk("Garantia de um ano", 2)])
    assert "Garantia de um ano" in texts(second, "garantia")
    assert second.get_vector_count() == 2


def test_pdf_deleted_in_one_worker_leaves_the_other(tmp_path: Path, test_settings: Settings) -> None:
    first, second = worker(tmp_path, test_settings), worker(tmp_path, test_settings)
    first.add_documents([chunk("Troca em 30 dias", 1), chunk("Garantia de um ano", 2)])
    assert len(texts(second, "troca garantia")) == 2

    first.delete_document_chunks(1)
    assert texts(second, "troca") == ["Garantia de um ano"]
    first.delete_document_chunks(2)
    assert texts(second, "garantia") == []
    assert second.get_vector_count() == 0


def test_worker_with_old_copy_does_not_erase_the_other_pdf(
    tmp_path: Path, test_settings: Settings
) -> None:
    first, second = worker(tmp_path, test_settings), worker(tmp_path, test_settings)
    first.add_documents([chunk("Troca em 30 dias", 1)])
    second.load()
    first.add_documents([chunk("Garantia de um ano", 2)])
    second.add_documents([chunk("Entrega em 2 dias", 3)])

    assert worker(tmp_path, test_settings).get_vector_count() == 3


def test_search_without_changes_does_not_read_the_disk_again(
    tmp_path: Path, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = worker(tmp_path, test_settings)
    manager.add_documents([chunk("Troca em 30 dias", 1)])
    monkeypatch.setattr(
        vector_store.FAISS, "load_local", lambda *a, **k: pytest.fail("releu o indice sem precisar")
    )
    assert texts(manager, "troca") == ["Troca em 30 dias"]


def _write_many(folder: Path, settings: Settings, start: int) -> None:
    manager = worker(folder, settings)
    for number in range(start, start + 8):
        manager.replace_document_chunks(document_id=number, chunks=[chunk(f"Regra {number}", number)])
        manager.similarity_search_with_score("regra", k=3)


def test_two_real_processes_write_at_the_same_time(tmp_path: Path, test_settings: Settings) -> None:
    context = multiprocessing.get_context("spawn")
    jobs = [
        context.Process(target=_write_many, args=(tmp_path, test_settings, start)) for start in (0, 100)
    ]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(120)
    assert [job.exitcode for job in jobs] == [0, 0]
    assert worker(tmp_path, test_settings).get_vector_count() == 16


def test_other_worker_searches_with_the_model_that_made_the_index(
    tmp_path: Path, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Sized(DeterministicTokenEmbeddings):
        """Cada modelo devolve um vetor de tamanho diferente, como acontece de verdade."""

        def __init__(self, size: int) -> None:
            super().__init__()
            self.size = size

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return [[1.0] * self.size for _ in texts]

        def embed_query(self, text: str) -> list[float]:
            return [1.0] * self.size

    new_model = ("openai", "text-embedding-3-small")
    monkeypatch.setattr(
        vector_store,
        "build_embeddings",
        lambda _settings, choice=None: Sized(5 if choice == new_model else 3),
    )
    first, second = (
        FaissVectorStoreManager(vector_store_dir=tmp_path, settings=test_settings) for _ in range(2)
    )
    first.add_documents([chunk("Troca em 30 dias", 1)])
    assert texts(second, "troca") == ["Troca em 30 dias"]

    # O segundo processo ainda nao leu a escolha nova no banco, e mesmo assim nao pode falhar
    first.switch_embeddings(Sized(5), lambda: None, model=new_model)
    assert texts(second, "troca") == ["Troca em 30 dias"]
    second.add_documents([chunk("Garantia de um ano", 2)])
    assert len(texts(first, "garantia")) == 2


def test_failed_reading_keeps_the_document_in_the_search(
    tmp_path: Path, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = worker(tmp_path, test_settings)
    manager.add_documents([chunk("Troca em 30 dias", 1)])

    def broken(*_args: object) -> list[list[float]]:
        raise RuntimeError("sem cota")

    monkeypatch.setattr(DeterministicTokenEmbeddings, "embed_documents", broken)
    with pytest.raises(RuntimeError):
        manager.replace_document_chunks(document_id=1, chunks=[chunk("Troca em 7 dias", 1)])
    assert texts(manager, "troca") == ["Troca em 30 dias"]
