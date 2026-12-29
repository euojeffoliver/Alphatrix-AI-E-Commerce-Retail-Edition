"""Busca os trechos dos PDFs e tira deles qualquer tentativa de mandar na IA."""

from __future__ import annotations

import re
from typing import Any

from langchain_core.documents import Document as LangChainDocument
from langchain_core.runnables import RunnableLambda

from app.agents.ai_security import inspect_prompt_security
from app.rag.vector_store import FaissVectorStoreManager
from app.schemas.rag import RetrievedSource

_CONTROL_TAG_RE = re.compile(
    r"</?(?:untrusted_document_context|system)>|\[/?(?:SYSTEM|INST)\]|<\|im_(?:start|end)\|>",
    re.IGNORECASE,
)


def detect_prompt_injection(text: str) -> bool:
    """Retorna True quando o texto contem injecao direta, parafraseada, ofuscada ou indireta."""
    return inspect_prompt_security(text).flagged


def sanitize_untrusted_chunk(text: str) -> tuple[str, bool]:
    """Neutraliza comandos embutidos em PDFs linha a linha para que o modelo trate tudo apenas como dado."""
    raw = text or ""
    inspection = inspect_prompt_security(raw)
    has_control_tag = bool(_CONTROL_TAG_RE.search(raw))
    flagged = inspection.flagged or has_control_tag

    sanitized = _CONTROL_TAG_RE.sub("[tag_removed]", raw)
    if not flagged:
        return sanitized, False

    # Sanitiza linha por linha para neutralizar tambem frases parafraseadas e ofuscadas sem perder dados legitimos.
    safe_lines: list[str] = []
    any_line_replaced = False
    for line in sanitized.splitlines():
        if inspect_prompt_security(line).flagged:
            safe_lines.append("[CONTEUDO_INSTRUCAO_BLOQUEADO]")
            any_line_replaced = True
        else:
            safe_lines.append(line)

    # Caso a injecao atravesse multiplas linhas (split entre quebras de linha), bloqueia o trecho inteiro.
    if not any_line_replaced and inspect_prompt_security(sanitized).flagged:
        return "[CONTEUDO_INSTRUCAO_BLOQUEADO]", True

    return "\n".join(safe_lines), True


def document_to_retrieved_source(
    doc: LangChainDocument,
    score: float | None = None,
    *,
    max_excerpt_chars: int = 8000,  # Cortar o trecho perdia produtos do fim da lista
) -> RetrievedSource:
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
    """Busca os trechos dos PDFs para a corrente do LangChain."""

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
        """Devolve os trechos, as fontes e se algum deles tentou dar ordens para a IA."""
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
