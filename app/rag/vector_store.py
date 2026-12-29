"""Indice FAISS, onde a busca nos PDFs acontece.

Aqui fica so o que veio dos PDFs. O estoque da vitrine continua no banco.

O servidor roda em mais de um processo, e cada um guarda uma copia do indice na memoria. O selo gravado no
disco muda a cada alteracao: quando ele e outro, a copia esta velha e e lida de novo.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import faiss
from langchain_community.docstore.in_memory import InMemoryDocstore
from langchain_community.vectorstores import FAISS
from langchain_core.documents import Document as LangChainDocument
from langchain_core.embeddings import Embeddings

from app.config import Settings, get_settings
from app.exceptions import DomainValidationError
from app.rag.old_index import read_old_docstore
from app.services.ai_functions import build_embeddings, function_choice
from app.text_match import fix_typos, plain, product_words, vocabulary

try:
    import fcntl
except ImportError:  # Windows: so desenvolvimento, com um processo
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

FAISS_INDEX_NAME = "index"
FAISS_CHECKSUM_FILENAME = "index.integrity.sha256"
FAISS_MODEL_FILENAME = "index.model"


class FaissVectorStoreManager:
    """O indice FAISS: carrega, grava, atualiza e busca."""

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
        self._embeddings_from_settings = embeddings is None
        self._embeddings_factory = embeddings_factory
        # Empresa e modelo de `_embeddings`; None quando ele veio pronto de fora
        self._model: tuple[str, str] | None = None
        self._store: FAISS | None = None
        self._seal: str | None = None
        # Palavras dos PDFs e o selo do indice de onde sairam
        self._words: tuple[str | None, set[str]] | None = None
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._is_writing = False

    @contextmanager
    def _file_lock(self, name: str, *, shared: bool = False) -> Iterator[None]:
        """Trava entre processos. O sistema a solta sozinho se o processo cair."""
        self.vector_store_dir.mkdir(parents=True, exist_ok=True)
        with (self.vector_store_dir / f".{name}.lock").open("a") as handle:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            yield

    @contextmanager
    def _writing(self) -> Iterator[None]:
        """Uma alteracao por vez entre todos os processos. As buscas nao esperam por ela."""
        with self._write_lock:
            if self._is_writing:
                yield
                return
            with self._file_lock("write"):
                self._is_writing = True
                try:
                    yield
                finally:
                    self._is_writing = False

    def reset_embeddings(self) -> None:
        """Descarta o cliente em cache para a proxima busca usar a chave nova do Gemini."""
        if self._embeddings_factory is None and self._embeddings_from_settings:
            with self._lock:
                self._embeddings = None
                self._model = None
                self._store = None

    def _resolve_embeddings(self) -> Embeddings:
        if self._embeddings is not None:
            return self._embeddings
        if self._embeddings_factory is not None:
            self._embeddings = self._embeddings_factory()
            return self._embeddings
        self._model = function_choice(self._settings, "documents")
        self._embeddings = build_embeddings(self._settings, self._model)
        return self._embeddings

    def _embeddings_of_disk_index(self) -> Embeddings:
        """A busca usa o modelo que fez o indice. Outro processo pode ter acabado de troca-lo."""
        path = self.model_file_path
        if path.exists() and self._embeddings_from_settings and self._embeddings_factory is None:
            provider, _, name = path.read_text(encoding="utf-8").strip().partition(":")
            if (provider, name) != self._model:
                self._embeddings = build_embeddings(self._settings, (provider, name))
                self._model = (provider, name)
        return self._resolve_embeddings()

    @property
    def index_file_path(self) -> Path:
        return self.vector_store_dir / f"{FAISS_INDEX_NAME}.faiss"

    @property
    def docstore_file_path(self) -> Path:
        """Os textos dos trechos. Em JSON: abrir o arquivo nunca executa nada."""
        return self.vector_store_dir / f"{FAISS_INDEX_NAME}.json"

    @property
    def old_docstore_file_path(self) -> Path:
        """Como os textos eram guardados antes. Lido ate a proxima gravacao, que o troca pelo JSON."""
        return self.vector_store_dir / f"{FAISS_INDEX_NAME}.pkl"

    @property
    def checksum_file_path(self) -> Path:
        return self.vector_store_dir / FAISS_CHECKSUM_FILENAME

    @property
    def model_file_path(self) -> Path:
        return self.vector_store_dir / FAISS_MODEL_FILENAME

    def _disk_seal(self) -> str | None:
        try:
            return self.checksum_file_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None

    def _memory_is_current(self) -> bool:
        return self._store is not None and self._seal == self._disk_seal()

    def _compute_disk_mac(self, directory: Path | None = None) -> str:
        """Selo HMAC dos dois arquivos do indice."""
        target_dir = directory or self.vector_store_dir
        idx_path = target_dir / f"{FAISS_INDEX_NAME}.faiss"
        texts_path = target_dir / f"{FAISS_INDEX_NAME}.json"
        if not texts_path.exists():
            texts_path = target_dir / f"{FAISS_INDEX_NAME}.pkl"
        key = self._settings.secret_key.get_secret_value().encode("utf-8")
        mac = hmac.new(key, digestmod=hashlib.sha256)
        mac.update(idx_path.read_bytes())
        mac.update(b"|")
        mac.update(texts_path.read_bytes())
        model_path = target_dir / FAISS_MODEL_FILENAME
        if model_path.exists():  # Indices antigos nao tem este arquivo
            mac.update(b"|")
            mac.update(model_path.read_bytes())
        return mac.hexdigest()

    def _verify_disk_integrity(self) -> None:
        """Sem o selo certo, o indice nao abre: alguem mexeu no arquivo por fora."""
        if not self.checksum_file_path.exists():
            logger.error("FAISS vector store integrity seal missing; refusing deserialization.")
            raise DomainValidationError(
                "O índice dos PDFs está sem o selo de segurança. Indexe os documentos de novo.",
                details={"component": "faiss_vector_store"},
            )
        expected = self.checksum_file_path.read_text(encoding="utf-8").strip()
        actual = self._compute_disk_mac()
        if not hmac.compare_digest(expected, actual):
            logger.error("FAISS vector store integrity verification failed! Refusing deserialization.")
            raise DomainValidationError(
                "O índice dos PDFs foi alterado por fora. Indexe os documentos de novo.",
                details={"component": "faiss_vector_store"},
            )

    def exists_on_disk(self) -> bool:
        return self.index_file_path.exists() and (
            self.docstore_file_path.exists() or self.old_docstore_file_path.exists()
        )

    def _read_texts(self) -> tuple[InMemoryDocstore, dict[int, str]]:
        """Os trechos e a posicao de cada um no indice."""
        if not self.docstore_file_path.exists():
            return read_old_docstore(self.old_docstore_file_path)
        saved = json.loads(self.docstore_file_path.read_text(encoding="utf-8"))
        texts = {
            key: LangChainDocument(page_content=item["text"], metadata=item["metadata"])
            for key, item in saved["chunks"].items()
        }
        return InMemoryDocstore(texts), dict(enumerate(saved["order"]))

    def _write_files(self, folder: Path) -> None:
        store = self._store
        assert store is not None
        faiss.write_index(store.index, str(folder / f"{FAISS_INDEX_NAME}.faiss"))
        positions = store.index_to_docstore_id
        chunks: dict[str, LangChainDocument] = getattr(store.docstore, "_dict", {})
        saved = {
            "order": [positions[place] for place in sorted(positions)],
            "chunks": {key: {"text": doc.page_content, "metadata": doc.metadata} for key, doc in chunks.items()},
        }
        (folder / f"{FAISS_INDEX_NAME}.json").write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")

    def load(self, *, force_reload: bool = False) -> FAISS | None:
        """Abre o indice gravado, depois de conferir o selo."""
        with self._lock:
            if not force_reload and self._memory_is_current():
                return self._store

            with self._file_lock("swap", shared=True):
                if not self.exists_on_disk():
                    self._store = None
                    self._seal = None
                    return None

                self._verify_disk_integrity()
                embeddings = self._embeddings_of_disk_index()
                texts, positions = self._read_texts()
                self._store = FAISS(embeddings, faiss.read_index(str(self.index_file_path)), texts, positions)
                self._seal = self._disk_seal()
                return self._store

    def save(self) -> None:
        """Grava o indice com um selo HMAC. Arquivo alterado por fora nao abre depois."""
        with self._lock:
            if self._store is None:
                return
            self.vector_store_dir.mkdir(parents=True, exist_ok=True)
            stage_dir = self.vector_store_dir / f".stage_{os.getpid()}_{secrets.token_hex(4)}"
            stage_dir.mkdir(parents=True, exist_ok=True)
            try:
                self._write_files(stage_dir)
                staged_model = stage_dir / FAISS_MODEL_FILENAME
                if self._model is not None:
                    staged_model.write_text(":".join(self._model), encoding="utf-8")
                staged_checksum = stage_dir / FAISS_CHECKSUM_FILENAME
                seal = self._compute_disk_mac(stage_dir)
                staged_checksum.write_text(seal, encoding="utf-8")

                with self._file_lock("swap"):
                    os.replace(stage_dir / f"{FAISS_INDEX_NAME}.faiss", self.index_file_path)
                    os.replace(stage_dir / f"{FAISS_INDEX_NAME}.json", self.docstore_file_path)
                    self.old_docstore_file_path.unlink(missing_ok=True)
                    if self._model is not None:
                        os.replace(staged_model, self.model_file_path)
                    else:
                        self.model_file_path.unlink(missing_ok=True)
                    os.replace(staged_checksum, self.checksum_file_path)
                self._seal = seal
            except Exception:
                # A memoria nao pode ficar diferente do que esta gravado
                self._store = None
                raise
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

    def clear_disk_index(self) -> None:
        with self._writing(), self._lock, self._file_lock("swap"):
            self._store = None
            self._seal = None
            for file_path in (
                self.index_file_path,
                self.docstore_file_path,
                self.old_docstore_file_path,
                self.model_file_path,
                self.checksum_file_path,
            ):
                file_path.unlink(missing_ok=True)

    def add_documents(self, chunks: list[LangChainDocument]) -> int:
        if not chunks:
            return 0
        with self._writing():
            return self._add_embedded(chunks, *self._embed(chunks))

    def _embed(
        self, chunks: list[LangChainDocument]
    ) -> tuple[list[list[float]], Embeddings, tuple[str, str] | None]:
        """Le os trechos com o modelo do indice. Demora, entao fica fora da trava das buscas."""
        with self._lock:
            self.load()
            embeddings = self._resolve_embeddings()
            model = self._model
        return embeddings.embed_documents([doc.page_content for doc in chunks]), embeddings, model

    def _add_embedded(
        self,
        chunks: list[LangChainDocument],
        vectors: list[list[float]],
        embeddings: Embeddings,
        model: tuple[str, str] | None,
    ) -> int:
        pairs = list(zip([doc.page_content for doc in chunks], vectors, strict=True))
        metadatas = [doc.metadata for doc in chunks]
        with self._lock:
            store = self.load()
            if store is None:
                self._embeddings, self._model = embeddings, model
                self._store = FAISS.from_embeddings(pairs, embeddings, metadatas=metadatas)
            else:
                store.add_embeddings(pairs, metadatas=metadatas)
            self.save()
            logger.info(
                "Indexed %d chunks into FAISS (total_vectors=%d)",
                len(chunks),
                self.get_vector_count(),
            )
            return len(chunks)

    def delete_document_chunks(self, document_id: int) -> int:
        with self._writing(), self._lock:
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
            except (ValueError, KeyError, RuntimeError, OSError) as exc:
                logger.warning(
                    "In-place FAISS delete fallback to clean rebuild for document_id=%d (%s)",
                    document_id,
                    type(exc).__name__,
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
        with self._writing():
            # Le antes de apagar: se a leitura falhar, o documento continua na busca
            embedded = self._embed(chunks) if chunks else None
            with self._lock:
                self.delete_document_chunks(document_id)
                return self._add_embedded(chunks, *embedded) if embedded else 0

    def rebuild_index(self, all_chunks: list[LangChainDocument]) -> int:
        with self._writing(), self._lock:
            if not all_chunks:
                self.clear_disk_index()
                return 0
            embeddings = self._resolve_embeddings()
            self._store = FAISS.from_documents(all_chunks, embeddings)
            self.save()
            return len(all_chunks)

    def switch_embeddings(
        self,
        embeddings: Embeddings,
        commit: Callable[[], None],
        *,
        model: tuple[str, str] | None = None,
    ) -> int:
        """Refaz o indice com outro modelo e so entao troca. As buscas seguem no antigo ate o fim.

        `commit` grava a escolha do modelo; ele roda junto da troca do arquivo porque vetores de um
        modelo nao servem para a busca de outro.
        """
        ready: dict[str, list[float]] = {}

        def embed_missing() -> dict[str, LangChainDocument]:
            store = self.load()
            docs: dict[str, LangChainDocument] = (
                dict(getattr(store.docstore, "_dict", {})) if store is not None else {}
            )
            missing = [key for key in docs if key not in ready]
            vectors = embeddings.embed_documents([docs[key].page_content for key in missing])
            ready.update(zip(missing, vectors, strict=True))
            return docs

        embed_missing()
        with self._writing(), self._lock:
            # PDF enviado ou apagado durante a leitura
            docs = embed_missing()
            self._model = model
            if docs:
                self._store = FAISS.from_embeddings(
                    [(doc.page_content, ready[key]) for key, doc in docs.items()],
                    embeddings,
                    metadatas=[doc.metadata for doc in docs.values()],
                    ids=list(docs),
                )
                self.save()
            self._embeddings = embeddings
            commit()
        return len(docs)

    def _matches_filter(self, doc: LangChainDocument, clean_filter: dict[str, Any] | None) -> bool:
        if not clean_filter:
            return True
        meta = doc.metadata or {}
        return all(meta.get(k) == v for k, v in clean_filter.items())

    def all_chunks(self) -> list[LangChainDocument]:
        store = self.load()
        return list(getattr(store.docstore, "_dict", {}).values()) if store is not None else []

    def search_words(self, query: str) -> list[str]:
        """As palavras da busca, com o erro de digitacao trocado pela palavra que existe nos PDFs."""
        words = product_words(query)
        if not words:
            return []
        if self._words is None or self._words[0] != self._seal:
            self._words = (self._seal, vocabulary(doc.page_content for doc in self.all_chunks()))
        return fix_typos(words, self._words[1])

    def _lexical_docstore_matches(
        self,
        store: FAISS,
        query: str,
        *,
        limit: int,
        clean_filter: dict[str, Any] | None = None,
    ) -> list[tuple[LangChainDocument, float]]:
        """Metade da busca hibrida: acha codigo e nome exato, que o significado sozinho erra."""
        tokens = self.search_words(query)
        if not tokens:
            return []

        docstore_dict: dict[str, LangChainDocument] = getattr(store.docstore, "_dict", {})
        scored: list[tuple[int, float, LangChainDocument]] = []
        for doc in docstore_dict.values():
            if not self._matches_filter(doc, clean_filter):
                continue
            norm_content = plain(doc.page_content)
            hits = sum(1 for tok in tokens if tok in norm_content)
            if hits > 0:
                phrase_bonus = 2 if len(tokens) >= 2 and " ".join(tokens[:2]) in norm_content else 0
                coverage = (hits + phrase_bonus) / (len(tokens) + 2)
                # Aqui a nota e distancia: quanto menor, mais parecido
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
        """Busca hibrida: junta o que combina pelo significado com o que combina pela palavra."""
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
        with self._lock:
            if self._store is not None and self._memory_is_current():
                return int(self._store.index.ntotal)
        if not self.exists_on_disk():
            return 0
        try:
            import faiss

            raw_index = faiss.read_index(str(self.index_file_path))
            return int(raw_index.ntotal)
        except (OSError, RuntimeError, ValueError, ImportError) as exc:
            logger.warning("Could not read FAISS index metadata (%s)", type(exc).__name__)
            return 0

    def get_stats(self) -> dict[str, Any]:
        return {
            "vector_store_exists": self.exists_on_disk(),
            "indexed_vectors": self.get_vector_count(),
        }
