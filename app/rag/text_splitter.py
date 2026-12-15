"""Segmentacao de documentos em chunks com sobreposicao usando RecursiveCharacterTextSplitter."""

from __future__ import annotations

from langchain_core.documents import Document as LangChainDocument
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.config import Settings, get_settings


def build_text_splitter(
    *,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    settings: Settings | None = None,
) -> RecursiveCharacterTextSplitter:
    """Create a configured RecursiveCharacterTextSplitter for documentary chunks."""
    resolved = settings or get_settings()
    effective_size = chunk_size if chunk_size is not None else resolved.rag_chunk_size
    effective_overlap = chunk_overlap if chunk_overlap is not None else resolved.rag_chunk_overlap

    if effective_overlap >= effective_size:
        raise ValueError("chunk_overlap must be strictly smaller than chunk_size")

    return RecursiveCharacterTextSplitter(
        chunk_size=effective_size,
        chunk_overlap=effective_overlap,
        length_function=len,
        separators=["\n\n", "\n", ". ", "; ", ", ", " ", ""],
        add_start_index=True,
    )


def split_documents(
    documents: list[LangChainDocument],
    *,
    chunk_size: int | None = None,
    chunk_overlap: int | None = None,
    settings: Settings | None = None,
) -> list[LangChainDocument]:
    """Split normalized page documents into overlapping chunks while preserving source metadata."""
    if not documents:
        return []

    splitter = build_text_splitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        settings=settings,
    )
    chunks = splitter.split_documents(documents)

    total_chunks = len(chunks)
    enriched_chunks: list[LangChainDocument] = []
    for chunk_idx, chunk in enumerate(chunks):
        metadata = dict(chunk.metadata)
        doc_id = metadata.get("document_id", "unknown")
        page = metadata.get("page", 1)
        metadata["chunk_index"] = chunk_idx
        metadata["chunk_total"] = total_chunks
        metadata["chunk_id"] = f"doc{doc_id}_p{page}_c{chunk_idx}"
        enriched_chunks.append(
            LangChainDocument(page_content=chunk.page_content, metadata=metadata)
        )

    return enriched_chunks
