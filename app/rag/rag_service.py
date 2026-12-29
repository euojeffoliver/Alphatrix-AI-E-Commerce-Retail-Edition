"""Servico de gerenciamento documental (upload, vetorizacao FAISS e consultas RAG)."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from pathlib import Path

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.base import utc_now
from app.database.models import Document
from app.exceptions import ConfigurationError, DomainValidationError, ResourceNotFoundError
from app.rag.chains import execute_rag_query
from app.rag.document_loader import (
    compute_file_hash,
    load_pdf_documents,
    sanitize_filename,
    validate_pdf_upload,
)
from app.rag.retriever import KnowledgeBaseRetriever
from app.rag.stock_margin import apply_inventory_safety_buffer
from app.rag.text_splitter import split_documents
from app.rag.vector_store import FaissVectorStoreManager
from app.schemas.rag import (
    DocumentListResponse,
    DocumentResponse,
    RagQueryResponse,
    RagSearchResponse,
    RagStatusResponse,
    RetrievedSource,
)
from app.agents.ai_security import sanitize_ai_output
from app.services.llm_factory import (
    chat_choice,
    classify_gemini_error,
    function_choice,
    get_chat_model,
    missing_key_error,
    provider_key,
)
from app.text_match import has_all, match_scores

logger = logging.getLogger(__name__)


DOCUMENT_CATEGORIES = ("catalogo", "politicas")


def _only_wanted_lines(sources: list[RetrievedSource], words: list[str]) -> list[RetrievedSource]:
    """Um trecho da lista de estoque tem uns 20 produtos: ficam so as linhas do que foi pedido.

    Quando a lista tem o nome inteiro, os trechos dela que so parecem com o pedido saem.
    """
    def is_list(source: RetrievedSource) -> bool:
        return source.category == "catalogo" and "| Estoque:" in source.excerpt

    lines = [line for source in sources if is_list(source) for line in source.excerpt.split("\n")]
    scores = dict(zip(lines, match_scores(words, lines), strict=True))
    best = max(scores.values(), default=0)
    if not best:
        return sources
    wanted = {line for line, score in scores.items() if score == best}
    found_all = any(has_all(words, line) for line in wanted)
    kept = []
    for source in sources:
        chosen = [line for line in source.excerpt.split("\n") if line in wanted] if is_list(source) else []
        if chosen:
            source.excerpt = "\n".join(chosen)
        if chosen or not is_list(source) or not found_all:
            kept.append(source)
    return kept


class RagService:
    """Cuida do PDF do envio ate a resposta: arquivo, banco, FAISS e pergunta."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        embeddings: Embeddings | None = None,
        embeddings_factory: Callable[[], Embeddings] | None = None,
        llm: BaseChatModel | None = None,
        llm_factory: Callable[[], BaseChatModel] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._embeddings_override = embeddings
        self._embeddings_factory_override = embeddings_factory
        self.vector_store_manager = FaissVectorStoreManager(
            vector_store_dir=self.settings.resolved_vector_store_dir,
            embeddings=embeddings,
            embeddings_factory=embeddings_factory,
            settings=self.settings,
        )
        self.retriever = KnowledgeBaseRetriever(self.vector_store_manager)
        self._llm = llm
        self._llm_factory = llm_factory

    def _require_api_key(self, action: str) -> None:
        provider, _model = function_choice(self.settings, "documents")
        if provider_key(self.settings, provider) is None:
            raise missing_key_error(provider, action, scope="rag", action=action)

    def _resolve_llm(self) -> BaseChatModel:
        if self._llm is not None:
            return self._llm
        if self._llm_factory is not None:
            return self._llm_factory()
        return get_chat_model(self.settings)

    def _safe_document_path(self, stored_filename: str) -> Path:
        base_dir = self.settings.resolved_documents_dir.resolve()
        candidate = (base_dir / Path(stored_filename).name).resolve()
        if base_dir not in candidate.parents:
            raise DomainValidationError("Arquivo inválido.")
        return candidate

    def _find_duplicate(self, db: Session, file_hash: str, *, replace_existing: bool) -> Document | None:
        existing = db.scalar(select(Document).where(Document.file_hash == file_hash))
        if existing is not None and not replace_existing:
            raise DomainValidationError(
                "Este PDF já está na base. Para ler de novo, use Atualizar Leitura.",
                details={
                    "existing_document_id": existing.id,
                    "existing_filename": existing.original_filename,
                    "file_hash": file_hash,
                },
            )
        return existing

    def _store_pdf(
        self,
        db: Session,
        existing: Document | None,
        *,
        content: bytes,
        file_hash: str,
        original_filename: str,
        category: str,
        uploaded_by_user_id: int | None,
    ) -> Document:
        """Grava o arquivo e o registro, ainda em leitura."""
        if existing is not None:
            self._safe_document_path(existing.filename).write_bytes(content)
            existing.original_filename = original_filename
            existing.category = category
            existing.file_size_bytes = len(content)
            existing.status = "processing"
            existing.error_message = None
            existing.uploaded_by_user_id = uploaded_by_user_id
            db.commit()
            return existing

        unique_filename = f"{secrets.token_hex(6)}_{sanitize_filename(original_filename)}"
        file_path = self._safe_document_path(unique_filename)
        file_path.write_bytes(content)
        document = Document(
            filename=unique_filename,
            original_filename=original_filename,
            file_hash=file_hash,
            file_path=str(file_path),
            file_size_bytes=len(content),
            page_count=0,
            chunk_count=0,
            category=category,
            status="processing",
            uploaded_by_user_id=uploaded_by_user_id,
        )
        db.add(document)
        db.commit()
        db.refresh(document)
        return document

    def _read_document(self, db: Session, document: Document, *, auto_index: bool) -> DocumentResponse:
        """Extrai o texto, divide em trechos e coloca na busca."""
        pages, total_pages = load_pdf_documents(
            file_path=self._safe_document_path(document.filename),
            document_id=document.id,
            original_filename=document.original_filename,
            file_hash=document.file_hash,
            category=document.category,
        )
        chunks = split_documents(pages, settings=self.settings)
        document.page_count = total_pages
        document.chunk_count = len(chunks)
        if auto_index:
            self.vector_store_manager.replace_document_chunks(document_id=document.id, chunks=chunks)
            document.status = "indexed"
            document.indexed_at = utc_now()
        else:
            document.status = "uploaded"
        document.error_message = None
        db.commit()
        db.refresh(document)
        return DocumentResponse.model_validate(document)

    @staticmethod
    def _mark_failed(db: Session, document: Document, message: str) -> None:
        document.status = "failed"
        document.error_message = message
        db.commit()

    def upload_and_process_pdf(
        self,
        db: Session,
        *,
        original_filename: str,
        content: bytes,
        category: str = "politicas",
        uploaded_by_user_id: int | None = None,
        replace_existing: bool = False,
        replaces_document_id: int | None = None,
        auto_index: bool = True,
    ) -> DocumentResponse:
        """Confere, guarda, divide em trechos e indexa um PDF."""
        validate_pdf_upload(
            filename=original_filename,
            content=content,
            max_size_bytes=self.settings.max_upload_size_bytes,
        )
        if auto_index and self._embeddings_override is None and self._embeddings_factory_override is None:
            self._require_api_key("vetorizar e gerar embeddings do documento no RAG")
        if replaces_document_id is not None and db.get(Document, replaces_document_id) is None:
            raise ResourceNotFoundError(
                "A lista que seria substituída não está mais na base. Atualize a página.",
                details={"document_id": replaces_document_id},
            )

        file_hash = compute_file_hash(content)
        existing = self._find_duplicate(db, file_hash, replace_existing=replace_existing)
        self.settings.ensure_directories()
        document = self._store_pdf(
            db,
            existing,
            content=content,
            file_hash=file_hash,
            original_filename=original_filename,
            # Duas categorias: a lista de estoque e as regras da loja. O que nao e lista e regra
            category="catalogo" if category.strip().lower() == "catalogo" else "politicas",
            uploaded_by_user_id=uploaded_by_user_id,
        )
        try:
            response = self._read_document(db, document, auto_index=auto_index)
        except DomainValidationError as exc:
            if existing is not None:
                self._mark_failed(db, document, exc.message)
            else:
                # PDF novo sem texto para ler: nao deixa registro nem arquivo para tras
                self._safe_document_path(document.filename).unlink(missing_ok=True)
                db.delete(document)
                db.commit()
            raise
        except ConfigurationError as exc:
            self._mark_failed(db, document, exc.message)
            raise
        except Exception as exc:
            logger.exception("Failed to index PDF document_id=%s", document.id)
            classified = classify_gemini_error(
                exc,
                context="vetorizar documento no RAG",
                model_name=function_choice(self.settings, "documents")[1],
            )
            self._mark_failed(db, document, classified.message[:300])
            raise classified from exc

        # A lista antiga so sai depois que a nova ja responde na busca
        if replaces_document_id not in (None, response.id) and response.status == "indexed":
            self.delete_document(db, document_id=replaces_document_id)
        return response

    def reindex_document(self, db: Session, *, document_id: int) -> DocumentResponse:
        """Le o PDF de novo e troca os vetores dele."""
        doc_record = db.get(Document, document_id)
        if doc_record is None:
            raise ResourceNotFoundError(
                "Documento não encontrado.",
                details={"document_id": document_id},
            )

        file_path = self._safe_document_path(doc_record.filename)
        if not file_path.exists():
            raise ResourceNotFoundError(
                "Stored PDF file for this document no longer exists on disk",
                details={"document_id": document_id},
            )

        if self._embeddings_override is None and self._embeddings_factory_override is None:
            self._require_api_key("reindexar documento no RAG")

        doc_record.status = "processing"
        doc_record.error_message = None
        db.commit()

        try:
            pages, total_pages = load_pdf_documents(
                file_path=file_path,
                document_id=doc_record.id,
                original_filename=doc_record.original_filename,
                file_hash=doc_record.file_hash,
                category=doc_record.category,
            )
            chunks = split_documents(pages, settings=self.settings)
            self.vector_store_manager.replace_document_chunks(
                document_id=doc_record.id,
                chunks=chunks,
            )
            doc_record.page_count = total_pages
            doc_record.chunk_count = len(chunks)
            doc_record.status = "indexed"
            doc_record.indexed_at = utc_now()
            doc_record.error_message = None
            db.commit()
            db.refresh(doc_record)
            return DocumentResponse.model_validate(doc_record)

        except (DomainValidationError, ConfigurationError) as exc:
            doc_record.status = "failed"
            doc_record.error_message = exc.message
            db.commit()
            raise

        except Exception as exc:
            logger.exception("Failed to reindex document_id=%s", document_id)
            classified = classify_gemini_error(
                exc,
                context="reindexar documento no RAG",
                model_name=function_choice(self.settings, "documents")[1],
            )
            doc_record.status = "failed"
            doc_record.error_message = classified.message[:300]
            db.commit()
            raise classified from exc

    def delete_document(self, db: Session, *, document_id: int) -> dict[str, int | str]:
        """Apaga o PDF dos tres lugares: FAISS, banco e arquivo."""
        doc_record = db.get(Document, document_id)
        if doc_record is None:
            raise ResourceNotFoundError(
                "Documento não encontrado.",
                details={"document_id": document_id},
            )

        file_path = self._safe_document_path(doc_record.filename)
        try:
            db.delete(doc_record)
            db.flush()
            removed_chunks = self.vector_store_manager.delete_document_chunks(document_id)
            db.commit()
        except Exception:
            db.rollback()
            raise

        if file_path.exists():
            file_path.unlink(missing_ok=True)

        return {
            "deleted_document_id": document_id,
            "removed_chunks": removed_chunks,
            "message": "Document and its vector chunks deleted successfully",
        }

    def list_documents(self, db: Session) -> DocumentListResponse:
        docs = db.scalars(
            select(Document).order_by(Document.created_at.desc(), Document.id.desc())
        ).all()
        return DocumentListResponse(
            total=len(docs),
            items=[DocumentResponse.model_validate(d) for d in docs],
        )

    def get_document(self, db: Session, *, document_id: int) -> DocumentResponse:
        doc = db.get(Document, document_id)
        if doc is None:
            raise ResourceNotFoundError(
                "Documento não encontrado.",
                details={"document_id": document_id},
            )
        return DocumentResponse.model_validate(doc)

    def semantic_search(
        self,
        *,
        query: str,
        k: int | None = None,
        category: str | None = None,
        document_id: int | None = None,
    ) -> RagSearchResponse:
        if category not in DOCUMENT_CATEGORIES:
            category = None  # Categoria inventada pela IA nao pode esconder a resposta
        if self._embeddings_override is None and self._embeddings_factory_override is None:
            self._require_api_key("buscar na base vetorial RAG")

        try:
            result = self.retriever.retrieve(
                query=query,
                k=k,
                category=category,
                document_id=document_id,
            )
        except Exception as exc:
            raise classify_gemini_error(
                exc,
                context="buscar na base vetorial RAG",
                model_name=function_choice(self.settings, "documents")[1],
            ) from exc
        sources = result["sources"]
        for src in sources:
            src.excerpt = apply_inventory_safety_buffer(src.excerpt, category=src.category)
        sources = _only_wanted_lines(sources, self.vector_store_manager.search_words(query))
        return RagSearchResponse(
            query=query,
            total_results=len(sources),
            results=sources,
        )

    def answer_question(
        self,
        *,
        question: str,
        k: int | None = None,
        category: str | None = None,
        document_id: int | None = None,
        structured: bool = False,
    ) -> RagQueryResponse:
        if self._llm is None and self._llm_factory is None:
            self._require_api_key("consultar o RAG com Gemini")

        if (
            not self.vector_store_manager.exists_on_disk()
            and self.vector_store_manager._store is None
        ):
            return execute_rag_query(
                question=question,
                retriever=self.retriever,
                llm=None,
                k=k,
                category=category,
                document_id=document_id,
                structured=structured,
            )

        try:
            llm = self._resolve_llm()
            response = execute_rag_query(
                question=question,
                retriever=self.retriever,
                llm=llm,
                k=k,
                category=category,
                document_id=document_id,
                structured=structured,
            )
        except Exception as exc:
            raise classify_gemini_error(
                exc,
                context="responder pela base de conhecimento",
                model_name=chat_choice(self.settings)[1],
            ) from exc
        response.answer = sanitize_ai_output(response.answer, self.settings)
        return response

    def get_status(self, db: Session) -> RagStatusResponse:
        rows = db.execute(
            select(Document.status, func.count(Document.id)).group_by(Document.status)
        ).all()
        counts = {str(status_val): int(cnt) for status_val, cnt in rows}
        total_docs = sum(counts.values())
        stats = self.vector_store_manager.get_stats()
        last_updated_at = db.scalar(select(func.max(Document.indexed_at))) or db.scalar(
            select(func.max(Document.updated_at))
        )
        return RagStatusResponse(
            vector_store_exists=bool(stats["vector_store_exists"]),
            indexed_vectors=int(stats["indexed_vectors"]),
            total_documents=total_docs,
            indexed_documents=counts.get("indexed", 0),
            failed_documents=counts.get("failed", 0),
            gemini_api_key_configured=self.settings.is_gemini_configured,
            llm_model=chat_choice(self.settings)[1],
            embedding_model=function_choice(self.settings, "documents")[1],
            chunk_size=self.settings.rag_chunk_size,
            chunk_overlap=self.settings.rag_chunk_overlap,
            retriever_k=self.settings.rag_retriever_k,
            last_updated_at=last_updated_at,
        )
