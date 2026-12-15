"""RAG pipeline package: PDF loader, text splitter, Gemini embeddings, FAISS, retriever, and LCEL chains."""

from app.rag.chains import (
    build_rag_prose_chain,
    build_rag_structured_chain,
    execute_rag_query,
    format_documents_with_prompt_template,
)
from app.rag.document_loader import (
    compute_file_hash,
    load_pdf_documents,
    normalize_extracted_text,
    sanitize_filename,
    validate_pdf_upload,
)
from app.rag.embeddings import get_embedding_model
from app.rag.retriever import KnowledgeBaseRetriever, detect_prompt_injection, sanitize_untrusted_chunk
from app.rag.text_splitter import build_text_splitter, split_documents
from app.rag.vector_store import FaissVectorStoreManager

__all__ = [
    "FaissVectorStoreManager",
    "KnowledgeBaseRetriever",
    "build_rag_prose_chain",
    "build_rag_structured_chain",
    "build_text_splitter",
    "compute_file_hash",
    "detect_prompt_injection",
    "execute_rag_query",
    "format_documents_with_prompt_template",
    "get_embedding_model",
    "load_pdf_documents",
    "normalize_extracted_text",
    "sanitize_filename",
    "sanitize_untrusted_chunk",
    "split_documents",
    "validate_pdf_upload",
]
