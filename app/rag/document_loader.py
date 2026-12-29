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
try:
    from pypdf.errors import PdfReadError, PyPdfError
except ImportError:  # pragma: no cover
    PdfReadError = ValueError  # type: ignore[assignment,misc]
    PyPdfError = ValueError  # type: ignore[assignment,misc]

from app.exceptions import DomainValidationError
from app.rag.stock_table import read_stock_pages

logger = logging.getLogger(__name__)

PDF_MAGIC_HEADER: Final[bytes] = b"%PDF-"
_FILENAME_SAFE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")
_WHITESPACE_RUN_PATTERN: Final[re.Pattern[str]] = re.compile(r"[ \t]+")
_MULTI_NEWLINE_PATTERN: Final[re.Pattern[str]] = re.compile(r"\n{3,}")


def sanitize_filename(original_filename: str) -> str:
    """Tira pasta e caractere estranho do nome do arquivo."""
    basename = Path(original_filename or "document.pdf").name
    cleaned = _FILENAME_SAFE_PATTERN.sub("_", basename).strip("._")
    if not cleaned:
        cleaned = "document.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned = f"{cleaned}.pdf"
    return cleaned[:180]


def compute_file_hash(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def validate_pdf_upload(
    *,
    filename: str,
    content: bytes,
    max_size_bytes: int,
) -> None:
    if not filename or not filename.lower().endswith(".pdf"):
        raise DomainValidationError(
            "Só arquivos PDF são aceitos aqui.",
            details={"filename": filename},
        )

    if not content:
        raise DomainValidationError(
            "O PDF está vazio.",
            details={"filename": filename},
        )

    if len(content) > max_size_bytes:
        max_mb = round(max_size_bytes / (1024 * 1024), 2)
        raise DomainValidationError(
            f"O PDF passa do limite de {max_mb} MB.",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )

    if not content.lstrip().startswith(PDF_MAGIC_HEADER):
        raise DomainValidationError(
            "Este arquivo não é um PDF de verdade.",
            details={"filename": filename},
        )


def normalize_extracted_text(raw_text: str) -> str:
    """Junta as linhas quebradas do PDF sem perder os paragrafos."""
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
    """Le o PDF e marca em cada pagina de onde ela veio. Devolve as paginas e o total delas."""
    if not file_path.exists() or not file_path.is_file():
        raise DomainValidationError(
            "O PDF não foi encontrado.",
            details={"file_path": str(file_path)},
        )

    try:
        loader = PyPDFLoader(str(file_path))
        raw_pages = loader.load()
        stock_pages = read_stock_pages(file_path) or {}
    except (PyPdfError, PdfReadError, OSError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("Failed to parse PDF '%s' (%s)", original_filename, type(exc).__name__)
        raise DomainValidationError(
            "O PDF está corrompido e não pôde ser lido.",
            details={"filename": original_filename, "reason": type(exc).__name__},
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
        zero_based_page = int(page_doc.metadata.get("page", idx))
        cleaned_text = normalize_extracted_text(stock_pages.get(zero_based_page) or page_doc.page_content)
        if not cleaned_text:
            continue

        metadata = {
            "document_id": document_id,
            "source": file_path.name,
            "filename": file_path.name,
            "original_filename": original_filename,
            "file_hash": file_hash,
            "category": category,
            "page_index": zero_based_page,
            "page": zero_based_page + 1,  # Para o cliente a primeira pagina e a 1, e nao a 0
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
