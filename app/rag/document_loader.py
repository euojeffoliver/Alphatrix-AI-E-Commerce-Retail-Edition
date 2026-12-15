"""Validacao de PDFs, extracao de texto com PyPDFLoader e enriquecimento de metadados."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Final

from langchain_community.document_loaders import PyPDFLoader
from langchain_core.documents import Document as LangChainDocument

from app.exceptions import DomainValidationError

logger = logging.getLogger(__name__)

PDF_MAGIC_HEADER: Final[bytes] = b"%PDF-"
_FILENAME_SAFE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_WHITESPACE_RUN_PATTERN: Final[re.Pattern[str]] = re.compile(r"[ \t]+")
_MULTI_NEWLINE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\n{3,}")


def sanitize_filename(original_filename: str) -> str:
    """Sanitize an uploaded filename to prevent path traversal and invalid characters."""
    basename = Path(original_filename or "document.pdf").name
    cleaned = _FILENAME_SAFE_PATTERN.sub("_", basename).strip("._")
    if not cleaned:
        cleaned = "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf"
    return cleaned[:180]


def compute_file_hash(content: bytes) -> str:
    """Return SHA-256 hex digest for deduplication and document integrity tracking."""
    return hashlib.sha256(content).hexdigest()


def validate_pdf_upload(
    *,
    filename: str,
    content: bytes,
    max_size_bytes: int,
) -> None:
    """Validate uploaded PDF extension, size limit, non-empty payload, and magic header."""
    if not filename or not filename.lower().endswith(".pdf"):
        raise DomainValidationError(
            "Only PDF files (.pdf) are accepted for knowledge base ingestion",
            details={"filename": filename},
        )

    if not content:
        raise DomainValidationError(
            "Uploaded PDF file is empty",
            details={"filename": filename},
        )

    if len(content) > max_size_bytes:
        max_mb = round(max_size_bytes / (1024 * 1024), 2)
        raise DomainValidationError(
            f"PDF file exceeds the maximum allowed size of {max_mb} MB",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )

    if not content.lstrip().startswith(PDF_MAGIC_HEADER):
        raise DomainValidationError(
            "Invalid PDF file: missing %PDF- header signature",
            details={"filename": filename},
        )


def normalize_extracted_text(raw_text: str) -> str:
    """Normalize PDF-extracted text while preserving paragraph readability."""
    if not raw_text:
        return ""
    text = raw_text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [_WHITESPACE_RUN_PATTERN.sub(" ", line).strip() for line in text.split("\n")]
    normalized = "\n".join(lines)
    normalized = _MULTI_NEWLINE_PATTERN.sub("\n\n", normalized)
    return normalized.strip()


def load_pdf_documents(
    *,
    file_path: Path,
    document_id: int,
    original_filename: str,
    file_hash: str,
    category: str = "general",
) -> tuple[list[LangChainDocument], int]:
    """Load, normalize, and attach traceability metadata to every page of a PDF via PyPDFLoader.

    Returns:
        Tuple of `(normalized_page_documents, total_page_count)`.

    Raises:
        DomainValidationError: If the PDF is corrupted, unreadable, or has no extractable text.
    """
    if not file_path.exists() or not file_path.is_file():
        raise DomainValidationError(
            "PDF file not found on disk",
            details={"file_path": str(file_path)},
        )

    try:
        loader = PyPDFLoader(str(file_path))
        raw_pages = loader.load()
    except Exception as exc:
        logger.warning("Failed to parse PDF '%s': %s", original_filename, exc)
        raise DomainValidationError(
            "Invalid or corrupted PDF file could not be processed",
            details={"filename": original_filename, "reason": str(exc)},
        ) from exc

    total_pages = len(raw_pages)
    if total_pages == 0:
        raise DomainValidationError(
            "PDF document contains no readable pages",
            details={"filename": original_filename},
        )

    indexed_at = datetime.now(timezone.utc).isoformat()
    normalized_docs: list[LangChainDocument] = []

    for idx, page_doc in enumerate(raw_pages):
        cleaned_text = normalize_extracted_text(page_doc.page_content)
        if not cleaned_text:
            continue

        zero_based_page = int(page_doc.metadata.get("page", idx))
        metadata = {
            "document_id": document_id,
            "source": file_path.name,
            "filename": file_path.name,
            "original_filename": original_filename,
            "file_hash": file_hash,
            "category": category,
            "page_index": zero_based_page,
            "page": zero_based_page + 1,  # 1-based page number for user citations
            "total_pages": total_pages,
            "indexed_at": indexed_at,
        }
        normalized_docs.append(
            LangChainDocument(page_content=cleaned_text, metadata=metadata)
        )

    if not normalized_docs:
        raise DomainValidationError(
            "PDF document contains no extractable text (e.g., blank or scanned image-only PDF)",
            details={"filename": original_filename, "total_pages": total_pages},
        )

    return normalized_docs, total_pages
