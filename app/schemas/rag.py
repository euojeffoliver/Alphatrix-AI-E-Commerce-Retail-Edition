"""Schemas Pydantic de ingestao de PDFs, busca semantica e perguntas RAG."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    original_filename: str
    file_hash: str
    file_size_bytes: int
    page_count: int
    chunk_count: int
    category: str
    status: str
    error_message: str | None = None
    uploaded_by_user_id: int | None = None
    indexed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class DocumentListResponse(BaseModel):
    total: int
    items: list[DocumentResponse]


class RetrievedSource(BaseModel):
    """Trecho encontrado, com o arquivo e a pagina de onde saiu."""

    document_id: int | None = None
    filename: str
    original_filename: str | None = None
    category: str = "general"
    page: int | None = None
    chunk_index: int | None = None
    chunk_id: str | None = None
    score: float | None = None
    excerpt: str


class RagSearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=1000)
    k: int | None = Field(default=None, ge=1, le=20)
    category: str | None = Field(default=None, max_length=64)
    document_id: int | None = Field(default=None, gt=0)


class RagSearchResponse(BaseModel):
    query: str
    total_results: int
    results: list[RetrievedSource]


class RagQueryRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=1500)
    k: int | None = Field(default=None, ge=1, le=20)
    category: str | None = Field(default=None, max_length=64)
    document_id: int | None = Field(default=None, gt=0)
    structured: bool = Field(
        default=False,
        description="When True, returns JsonOutputParser structured output alongside the answer.",
    )


class RagQueryResponse(BaseModel):
    question: str
    answer: str
    grounded: bool
    prompt_injection_detected: bool = False
    sources: list[RetrievedSource] = Field(default_factory=list)
    structured_output: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class RagStatusResponse(BaseModel):
    vector_store_exists: bool
    indexed_vectors: int
    total_documents: int
    indexed_documents: int
    failed_documents: int
    gemini_api_key_configured: bool
    llm_model: str
    embedding_model: str
    chunk_size: int
    chunk_overlap: int
    retriever_k: int
    last_updated_at: datetime | None = None
