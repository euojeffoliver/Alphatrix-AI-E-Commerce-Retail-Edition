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
from app.exceptions import (
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
    ResourceNotFoundError,
)
from app.logging_config import redact_sensitive_text
from app.rag.chains import apply_inventory_safety_buffer, execute_rag_query
from app.rag.document_loader import (
    compute_file_hash,
    load_pdf_documents,
    sanitize_filename,
    validate_pdf_upload,
)
from app.rag.retriever import KnowledgeBaseRetriever
from app.rag.text_splitter import split_documents
from app.rag.vector_store import FaissVectorStoreManager
from app.schemas.rag import (
    DocumentListResponse,
    DocumentResponse,
    RagQueryResponse,
    RagSearchResponse,
    RagStatusResponse,
)
from app.agents.ai_security import sanitize_ai_output
from app.services.llm_factory import classify_gemini_error, get_chat_model

logger = logging.getLogger(__name__)


class RagService:
    """Coordinates PDF storage, metadata persistence in SQL, FAISS indexing, and LCEL Q&A."""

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
        if not self.settings.is_gemini_configured:
            raise ConfigurationError(
                "Erro de API KEY: GOOGLE_API_KEY não está configurada ou é inválida no arquivo .env. "
                f"Adicione uma chave válida do Gemini para {action}.",
                details={"env_var": "GOOGLE_API_KEY", "scope": "rag", "action": action},
            )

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
            raise DomainValidationError("Invalid document storage path")
        return candidate

    def upload_and_process_pdf(
        self,
        db: Session,
        *,
        original_filename: str,
        content: bytes,
        category: str = "general",
        uploaded_by_user_id: int | None = None,
        replace_existing: bool = False,
        auto_index: bool = True,
    ) -> DocumentResponse:
        """Validate, store, extract, split, embed, and index an administrative PDF document."""
        validate_pdf_upload(
            filename=original_filename,
            content=content,
            max_size_bytes=self.settings.max_upload_size_bytes,
        )

        if auto_index and self._embeddings_override is None and self._embeddings_factory_override is None:
            self._require_api_key("vetorizar e gerar embeddings do documento no RAG")

        cleaned_category = (category or "general").strip().lower()[:64] or "general"
        file_hash = compute_file_hash(content)

        existing_doc = db.scalar(select(Document).where(Document.file_hash == file_hash))
        if existing_doc is not None and not replace_existing:
            raise DomainValidationError(
                "Duplicate document detected: an identical PDF is already registered",
                details={
                    "existing_document_id": existing_doc.id,
                    "existing_filename": existing_doc.original_filename,
                    "file_hash": file_hash,
                },
            )

        self.settings.ensure_directories()
        safe_name = sanitize_filename(original_filename)

        if existing_doc is not None and replace_existing:
            doc_record = existing_doc
            file_path = self._safe_document_path(doc_record.filename)
            file_path.write_bytes(content)
            doc_record.original_filename = original_filename
            doc_record.category = cleaned_category
            doc_record.file_size_bytes = len(content)
            doc_record.status = "processing"
            doc_record.error_message = None
            doc_record.uploaded_by_user_id = uploaded_by_user_id
            db.commit()
            is_new_record = False
        else:
            unique_filename = f"{secrets.token_hex(6)}_{safe_name}"
            file_path = self._safe_document_path(unique_filename)
            file_path.write_bytes(content)

            doc_record = Document(
                filename=unique_filename,
                original_filename=original_filename,
                file_hash=file_hash,
                file_path=str(file_path),
                file_size_bytes=len(content),
                page_count=0,
                chunk_count=0,
                category=cleaned_category,
                status="processing",
                uploaded_by_user_id=uploaded_by_user_id,
            )
            db.add(doc_record)
            db.commit()
            db.refresh(doc_record)
            is_new_record = True

        try:
            pages, total_pages = load_pdf_documents(
                file_path=file_path,
                document_id=doc_record.id,
                original_filename=doc_record.original_filename,
                file_hash=doc_record.file_hash,
                category=doc_record.category,
            )
            chunks = split_documents(pages, settings=self.settings)
            doc_record.page_count = total_pages
            doc_record.chunk_count = len(chunks)

            if auto_index:
                self.vector_store_manager.replace_document_chunks(
                    document_id=doc_record.id,
                    chunks=chunks,
                )
                doc_record.status = "indexed"
                doc_record.indexed_at = utc_now()
            else:
                doc_record.status = "uploaded"

            doc_record.error_message = None
            db.commit()
            db.refresh(doc_record)
            return DocumentResponse.model_validate(doc_record)

        except DomainValidationError as exc:
            # Invalid or non-extractable PDF: clean up brand-new invalid record and file
            if is_new_record:
                if file_path.exists():
                    file_path.unlink()
                db.delete(doc_record)
                db.commit()
            else:
                doc_record.status = "failed"
                doc_record.error_message = exc.message
                db.commit()
            raise

        except ConfigurationError as exc:
            doc_record.status = "failed"
            doc_record.error_message = exc.message
            db.commit()
            raise

        except Exception as exc:
            logger.exception("Failed to index PDF document_id=%s", doc_record.id)
            classified = classify_gemini_error(
                exc,
                context="vetorizar documento no RAG",
                model_name=self.settings.gemini_embedding_model,
            )
            doc_record.status = "failed"
            doc_record.error_message = classified.message[:300]
            db.commit()
            raise classified from exc

    def reindex_document(self, db: Session, *, document_id: int) -> DocumentResponse:
        """Re-extract, re-split, and update FAISS vectors for an existing Document."""
        doc_record = db.get(Document, document_id)
        if doc_record is None:
            raise ResourceNotFoundError(
                f"Document {document_id} not found",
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
                model_name=self.settings.gemini_embedding_model,
            )
            doc_record.status = "failed"
            doc_record.error_message = classified.message[:300]
            db.commit()
            raise classified from exc

    def delete_document(self, db: Session, *, document_id: int) -> dict[str, int | str]:
        """Remove DB row, FAISS vectors, and stored PDF safely without leaving stale DB state."""
        doc_record = db.get(Document, document_id)
        if doc_record is None:
            raise ResourceNotFoundError(
                f"Document {document_id} not found",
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
        """List all registered documents ordered by most recent first."""
        docs = db.scalars(
            select(Document).order_by(Document.created_at.desc(), Document.id.desc())
        ).all()
        return DocumentListResponse(
            total=len(docs),
            items=[DocumentResponse.model_validate(d) for d in docs],
        )

    def get_document(self, db: Session, *, document_id: int) -> DocumentResponse:
        """Retrieve metadata and vectorization status for a single document."""
        doc = db.get(Document, document_id)
        if doc is None:
            raise ResourceNotFoundError(
                f"Document {document_id} not found",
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
        """Execute semantic similarity search against the FAISS vector store."""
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
                model_name=self.settings.gemini_embedding_model,
            ) from exc
        sources = result["sources"]
        for src in sources:
            if hasattr(src, "snippet") and src.snippet:
                src.snippet = apply_inventory_safety_buffer(src.snippet)
            elif hasattr(src, "content") and src.content:
                src.content = apply_inventory_safety_buffer(src.content)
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
        """Run the full LangChain LCEL RAG chain and return answer with documentary sources."""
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
                context="consultar o RAG com Gemini",
                model_name=self.settings.gemini_llm_model,
            ) from exc
        response.answer = sanitize_ai_output(response.answer, self.settings)
        return response

    def get_status(self, db: Session) -> RagStatusResponse:
        """Return operational status of FAISS index and SQL-tracked documents via SQL COUNT."""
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
            llm_model=self.settings.gemini_llm_model,
            embedding_model=self.settings.gemini_embedding_model,
            chunk_size=self.settings.rag_chunk_size,
            chunk_overlap=self.settings.rag_chunk_overlap,
            retriever_k=self.settings.rag_retriever_k,
            last_updated_at=last_updated_at,
        )
