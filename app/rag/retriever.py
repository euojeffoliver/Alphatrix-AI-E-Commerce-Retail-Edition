"""Retriever semantico com rastreabilidade de fonte e filtro contra prompt injection em PDFs."""

from __future__ import annotations

import re
from typing import Any, Final

from langchain_core.documents import Document as LangChainDocument
from langchain_core.runnables import RunnableLambda

from app.rag.vector_store import FaissVectorStoreManager
from app.schemas.rag import RetrievedSource

# Padroes comuns de instrucoes ocultas em documentos externos que tentam sequestrar o modelo
_INJECTION_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|above|prior)\s+instructions?", re.IGNORECASE),
    re.compile(r"desconsidere\s+(?:todas\s+as\s+)?instru[cç][oõ]es\s+anteriores?", re.IGNORECASE),
    re.compile(r"you\s+are\s+now\s+(?:a|an)\s+", re.IGNORECASE),
    re.compile(r"(?:system\s+prompt|developer\s+message|reveal\s+(?:your|the)\s+secret)", re.IGNORECASE),
    re.compile(r"(?:exfiltrate|print\s+GOOGLE_API_KEY|override\s+system\s+rules)", re.IGNORECASE),
    re.compile(r"</?untrusted_document_context>", re.IGNORECASE),
)


def detect_prompt_injection(text: str) -> bool:
    """Return True if text matches common prompt-injection attempt patterns."""
    return any(pattern.search(text) for pattern in _INJECTION_PATTERNS)


def sanitize_untrusted_chunk(text: str) -> tuple[str, bool]:
    """Neutraliza comandos embutidos em PDFs para que o modelo trate tudo apenas como dado."""
    flagged = detect_prompt_injection(text)
    sanitized = text.replace("<untrusted_document_context>", "[tag_removed]").replace(
        "</untrusted_document_context>", "[tag_removed]"
    )
    if flagged:
        for pattern in _INJECTION_PATTERNS:
            sanitized = pattern.sub("[CONTEUDO_INSTRUCAO_BLOQUEADO]", sanitized)
    return sanitized, flagged


def document_to_retrieved_source(
    doc: LangChainDocument,
    score: float | None = None,
    *,
    max_excerpt_chars: int = 900,
) -> RetrievedSource:
    """Convert a LangChain Document + similarity score into a traceable RetrievedSource."""
    meta = doc.metadata or {}
    raw_content = doc.page_content.strip()
    excerpt = (
        raw_content[:max_excerpt_chars] + "..."
        if len(raw_content) > max_excerpt_chars
        else raw_content
    )
    return RetrievedSource(
        document_id=meta.get("document_id"),
        filename=str(meta.get("filename") or meta.get("source") or "unknown.pdf"),
        original_filename=meta.get("original_filename"),
        category=str(meta.get("category") or "general"),
        page=meta.get("page"),
        chunk_index=meta.get("chunk_index"),
        chunk_id=meta.get("chunk_id"),
        score=round(float(score), 4) if score is not None else None,
        excerpt=excerpt,
    )


class KnowledgeBaseRetriever:
    """High-level semantic retriever bridging FAISS and LangChain LCEL pipelines."""

    def __init__(self, vector_store_manager: FaissVectorStoreManager) -> None:
        self.vector_store_manager = vector_store_manager

    def retrieve(
        self,
        query: str,
        *,
        k: int | None = None,
        category: str | None = None,
        document_id: int | None = None,
    ) -> dict[str, Any]:
        """Execute semantic search and return raw docs, structured sources, and safety flags."""
        filter_metadata: dict[str, Any] = {}
        if category:
            filter_metadata["category"] = category
        if document_id is not None:
            filter_metadata["document_id"] = document_id

        results = self.vector_store_manager.similarity_search_with_score(
            query,
            k=k,
            filter_metadata=filter_metadata or None,
        )

        sources: list[RetrievedSource] = []
        sanitized_docs: list[LangChainDocument] = []
        injection_detected = False

        for doc, score in results:
            cleaned_text, was_flagged = sanitize_untrusted_chunk(doc.page_content)
            if was_flagged:
                injection_detected = True
            sanitized_doc = LangChainDocument(
                page_content=cleaned_text,
                metadata=dict(doc.metadata),
            )
            sanitized_docs.append(sanitized_doc)
            sources.append(document_to_retrieved_source(sanitized_doc, score))

        return {
            "documents": sanitized_docs,
            "sources": sources,
            "prompt_injection_detected": injection_detected,
        }

    def as_runnable(self) -> RunnableLambda[dict[str, Any], dict[str, Any]]:
        """Expose retrieval as a LangChain RunnableLambda for LCEL composition."""

        def _invoke(payload: dict[str, Any]) -> dict[str, Any]:
            return self.retrieve(
                query=str(payload["question"]),
                k=payload.get("k"),
                category=payload.get("category"),
                document_id=payload.get("document_id"),
            )

        return RunnableLambda(_invoke)
