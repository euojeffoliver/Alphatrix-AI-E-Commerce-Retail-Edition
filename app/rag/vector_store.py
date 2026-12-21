"""Gerenciador do indice vetorial FAISS para busca semantica em documentos PDF.

Regra de separacao:
- FAISS indexa somente conhecimento documental (catalogos PDF, manuais, politicas).
- Estoque operacional da loja continua sendo consultado no banco relacional (`Inventory`).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import shutil
import threading
from pathlib import Path
from typing import Any, Callable

from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document as LangChainDocument
from langchain_core.embeddings import Embeddings

from app.config import Settings, get_settings
from app.exceptions import DomainValidationError
from app.rag.embeddings import get_embedding_model

logger = logging.getLogger(__name__)

FAISS_INDEX_NAME = "index"
FAISS_CHECKSUM_FILENAME = "index.integrity.sha256"


class FaissVectorStoreManager:
    """Manages lifecycle, disk persistence, updates, and semantic queries for FAISS."""

    def __init__(
        self,
        *,
        vector_store_dir: Path | None = None,
        embeddings: Embeddings | None = None,
        embeddings_factory: Callable[[], Embeddings] | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self.vector_store_dir: Path = (
            vector_store_dir.resolve()
            if vector_store_dir is not None
            else self._settings.resolved_vector_store_dir
        )
        self._embeddings: Embeddings | None = embeddings
        self._embeddings_factory = embeddings_factory
        self._store: FAISS | None = None
        self._lock = threading.RLock()

    def _resolve_embeddings(self) -> Embeddings:
        if self._embeddings is not None:
            return self._embeddings
        if self._embeddings_factory is not None:
            self._embeddings = self._embeddings_factory()
            return self._embeddings
        self._embeddings = get_embedding_model(self._settings)
        return self._embeddings

    @property
    def index_file_path(self) -> Path:
        return self.vector_store_dir / f"{FAISS_INDEX_NAME}.faiss"

    @property
    def docstore_file_path(self) -> Path:
        return self.vector_store_dir / f"{FAISS_INDEX_NAME}.pkl"

    @property
    def checksum_file_path(self) -> Path:
        return self.vector_store_dir / FAISS_CHECKSUM_FILENAME

    def _compute_disk_mac(self, directory: Path | None = None) -> str:
        """Compute keyed HMAC-SHA256 over persisted FAISS index & pickle docstore."""
        target_dir = directory or self.vector_store_dir
        idx_path = target_dir / f"{FAISS_INDEX_NAME}.faiss"
        pkl_path = target_dir / f"{FAISS_INDEX_NAME}.pkl"
        key = self._settings.secret_key.get_secret_value().encode("utf-8")
        mac = hmac.new(key, digestmod=hashlib.sha256)
        mac.update(idx_path.read_bytes())
        mac.update(b"|")
        mac.update(pkl_path.read_bytes())
        return mac.hexdigest()

    def _verify_disk_integrity(self) -> None:
        """Valida o selo HMAC-SHA256 obrigatorio antes de desserializar o pickle local do FAISS."""
        if not self.checksum_file_path.exists():
            logger.error("FAISS vector store integrity seal missing; refusing deserialization.")
            raise DomainValidationError(
                "Vector store integrity check failed; integrity seal file is missing.",
                details={"component": "faiss_vector_store"},
            )
        expected = self.checksum_file_path.read_text(encoding="utf-8").strip()
        actual = self._compute_disk_mac()
        if not hmac.compare_digest(expected, actual):
            logger.error("FAISS vector store integrity verification failed! Refusing deserialization.")
            raise DomainValidationError(
                "Vector store integrity check failed; index files may have been tampered with.",
                details={"component": "faiss_vector_store"},
            )

    def exists_on_disk(self) -> bool:
        """Return True when both FAISS index and docstore metadata files exist."""
        return self.index_file_path.exists() and self.docstore_file_path.exists()

    def load(self, *, force_reload: bool = False) -> FAISS | None:
        """Load persisted FAISS index after verifying HMAC-SHA256 integrity."""
        with self._lock:
            if self._store is not None and not force_reload:
                return self._store

            if not self.exists_on_disk():
                self._store = None
                return None

            self._verify_disk_integrity()
            embeddings = self._resolve_embeddings()
            # `allow_dangerous_deserialization=True` e protegido pelo selo HMAC-SHA256 acima
            self._store = FAISS.load_local(
                folder_path=str(self.vector_store_dir),
                embeddings=embeddings,
                index_name=FAISS_INDEX_NAME,
                allow_dangerous_deserialization=True,
            )
            return self._store

    def save(self) -> None:
        """Persist the active FAISS index, docstore, and HMAC-SHA256 integrity seal atomically."""
        with self._lock:
            if self._store is None:
                return
            self.vector_store_dir.mkdir(parents=True, exist_ok=True)
            stage_dir = self.vector_store_dir / f".stage_{os.getpid()}_{secrets.token_hex(4)}"
            stage_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._store.save_local(
                    folder_path=str(stage_dir),
                    index_name=FAISS_INDEX_NAME,
                )
                staged_checksum = stage_dir / FAISS_CHECKSUM_FILENAME
                staged_checksum.write_text(self._compute_disk_mac(stage_dir), encoding="utf-8")

                os.replace(stage_dir / f"{FAISS_INDEX_NAME}.faiss", self.index_file_path)
                os.replace(stage_dir / f"{FAISS_INDEX_NAME}.pkl", self.docstore_file_path)
                os.replace(staged_checksum, self.checksum_file_path)
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

    def clear_disk_index(self) -> None:
        """Remove persisted FAISS files and clear in-memory store."""
        with self._lock:
            self._store = None
            for file_path in (
                self.index_file_path,
                self.docstore_file_path,
                self.checksum_file_path,
            ):
                if file_path.exists():
                    file_path.unlink()

    def add_documents(self, chunks: list[LangChainDocument]) -> int:
        """Embed and index documentary chunks into FAISS and persist to disk."""
        if not chunks:
            return 0

        with self._lock:
            embeddings = self._resolve_embeddings()
            existing = self.load()
            if existing is None:
                self._store = FAISS.from_documents(chunks, embeddings)
            else:
                existing.add_documents(chunks)
                self._store = existing

            self.save()
            logger.info(
                "Indexed %d chunks into FAISS (total_vectors=%d)",
                len(chunks),
                self.get_vector_count(),
            )
            return len(chunks)

    def delete_document_chunks(self, document_id: int) -> int:
        """Remove all indexed chunks associated with a specific `document_id` and persist."""
        with self._lock:
            store = self.load()
            if store is None:
                return 0

            docstore_dict: dict[str, LangChainDocument] = getattr(store.docstore, "_dict", {})
            ids_to_delete = [
                docstore_id
                for docstore_id, doc in docstore_dict.items()
                if doc.metadata.get("document_id") == document_id
            ]
            if not ids_to_delete:
                return 0

            remaining_docs = [
                doc
                for docstore_id, doc in docstore_dict.items()
                if docstore_id not in set(ids_to_delete)
            ]

            if not remaining_docs:
                self.clear_disk_index()
                logger.info(
                    "Removed last %d chunks (document_id=%d); FAISS index cleared",
                    len(ids_to_delete),
                    document_id,
                )
                return len(ids_to_delete)

            try:
                store.delete(ids_to_delete)
                self._store = store
                self.save()
            except Exception as exc:
                logger.warning(
                    "In-place FAISS delete fallback to clean rebuild for document_id=%d: %s",
                    document_id,
                    exc,
                )
                self.rebuild_index(remaining_docs)

            logger.info(
                "Deleted %d chunks for document_id=%d (remaining_vectors=%d)",
                len(ids_to_delete),
                document_id,
                self.get_vector_count(),
            )
            return len(ids_to_delete)

    def replace_document_chunks(
        self, *, document_id: int, chunks: list[LangChainDocument]
    ) -> int:
        """Atomically replace chunks for a document (update / reindex flow)."""
        with self._lock:
            self.delete_document_chunks(document_id)
            return self.add_documents(chunks)

    def rebuild_index(self, all_chunks: list[LangChainDocument]) -> int:
        """Rebuild the entire FAISS index from scratch from a clean list of chunks."""
        with self._lock:
            if not all_chunks:
                self.clear_disk_index()
                return 0
            embeddings = self._resolve_embeddings()
            self._store = FAISS.from_documents(all_chunks, embeddings)
            self.save()
            return len(all_chunks)

    def _matches_filter(self, doc: LangChainDocument, clean_filter: dict[str, Any] | None) -> bool:
        if not clean_filter:
            return True
        meta = doc.metadata or {}
        return all(meta.get(k) == v for k, v in clean_filter.items())

    def _lexical_docstore_matches(
        self,
        store: FAISS,
        query: str,
        *,
        limit: int,
        clean_filter: dict[str, Any] | None = None,
    ) -> list[tuple[LangChainDocument, float]]:
        """Hybrid lexical boost over FAISS docstore for exact SKU/product names in tabular PDFs."""
        import re
        import unicodedata

        def _norm(s: str) -> str:
            decomposed = unicodedata.normalize("NFKD", s.lower())
            return "".join(ch for ch in decomposed if not unicodedata.combining(ch))

        stopwords = {
            "tem", "temos", "quero", "queria", "qual", "quais", "quanto", "custa", "preco",
            "valor", "estoque", "produto", "produtos", "voce", "voces", "para", "com", "sem",
            "uma", "uns", "das", "dos", "que", "como", "sobre", "buscar", "procurar", "loja",
            "comprar", "ver", "disponivel", "unidades", "alphatrix",
        }
        norm_query = _norm(query)
        tokens = [
            t for t in re.findall(r"[a-z0-9]{3,}", norm_query) if t not in stopwords
        ]
        if not tokens:
            return []

        docstore_dict: dict[str, LangChainDocument] = getattr(store.docstore, "_dict", {})
        scored: list[tuple[int, float, LangChainDocument]] = []
        for doc in docstore_dict.values():
            if not self._matches_filter(doc, clean_filter):
                continue
            norm_content = _norm(doc.page_content)
            hits = sum(1 for tok in tokens if tok in norm_content)
            if hits > 0:
                phrase_bonus = 2 if len(tokens) >= 2 and " ".join(tokens[:2]) in norm_content else 0
                coverage = (hits + phrase_bonus) / (len(tokens) + 2)
                # Lower distance score = higher relevance (consistent with FAISS L2 distance)
                pseudo_distance = round(max(0.01, 0.35 - 0.30 * coverage), 4)
                scored.append((hits + phrase_bonus, pseudo_distance, doc))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [(doc, dist) for _, dist, doc in scored[:limit]]

    def similarity_search_with_score(
        self,
        query: str,
        *,
        k: int | None = None,
        filter_metadata: dict[str, Any] | None = None,
    ) -> list[tuple[LangChainDocument, float]]:
        """Run hybrid search (FAISS semantic similarity + lexical boost for tabular catalogs)."""
        store = self.load()
        if store is None:
            return []

        top_k = k if k is not None else self._settings.rag_retriever_k
        clean_filter = (
            {key: val for key, val in filter_metadata.items() if val is not None}
            if filter_metadata
            else None
        )

        if clean_filter:
            semantic_hits = store.similarity_search_with_score(
                query,
                k=top_k,
                filter=clean_filter,
                fetch_k=max(top_k * 6, 30),
            )
        else:
            semantic_hits = store.similarity_search_with_score(query, k=top_k)

        lexical_hits = self._lexical_docstore_matches(
            store, query, limit=top_k, clean_filter=clean_filter
        )

        merged: list[tuple[LangChainDocument, float]] = []
        seen_keys: set[str] = set()
        for doc, score in lexical_hits + semantic_hits:
            meta = doc.metadata or {}
            dedup_key = str(meta.get("chunk_id") or f"{meta.get('document_id')}:{doc.page_content[:80]}")
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            merged.append((doc, score))
            if len(merged) >= top_k:
                break

        return merged

    def get_vector_count(self) -> int:
        """Return number of vectors currently indexed in FAISS (0 when empty)."""
        if self._store is not None:
            return int(self._store.index.ntotal)
        if not self.exists_on_disk():
            return 0
        try:
            import faiss

            raw_index = faiss.read_index(str(self.index_file_path))
            return int(raw_index.ntotal)
        except Exception as exc:
            logger.warning("Could not read FAISS index metadata: %s", exc)
            return 0

    def get_stats(self) -> dict[str, Any]:
        """Return safe diagnostic metrics for the admin panel and RAG status endpoint."""
        return {
            "vector_store_exists": self.exists_on_disk(),
            "indexed_vectors": self.get_vector_count(),
        }
