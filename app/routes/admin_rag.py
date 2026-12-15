"""Rotas administrativas para upload de PDFs, vetorizacao FAISS e testes na base de conhecimento.

Todos os endpoints exigem autenticacao de administrador via `require_admin`.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.database.models import Candidate, Delivery, ExchangeRequest, Reservation, User
from app.database.session import get_db
from app.routes.deps import require_admin
from app.schemas.rag import (
    DocumentListResponse,
    DocumentResponse,
    RagQueryRequest,
    RagQueryResponse,
    RagSearchRequest,
    RagSearchResponse,
    RagStatusResponse,
)
from app.rag.rag_service import RagService
from app.services.analytics_service import build_admin_analytics
from app.services.upload_security import read_upload_bounded

router = APIRouter(prefix="/api/v1/admin", tags=["Admin RAG & Documents"])


def get_rag_service(request: Request) -> RagService:
    """Return the RagService instance attached to the active FastAPI application state."""
    return request.app.state.rag_service


@router.post(
    "/documents/upload",
    response_model=DocumentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Upload and vectorize a PDF document into FAISS (Admin only)",
)
async def upload_document(
    file: UploadFile = File(..., description="PDF file containing catalog, rules, or manuals"),
    category: str = Form(default="general", max_length=64),
    replace_existing: bool = Form(default=False),
    auto_index: bool = Form(default=True),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentResponse:
    content = await read_upload_bounded(
        file, max_bytes=rag_service.settings.max_upload_size_bytes
    )
    return await run_in_threadpool(
        rag_service.upload_and_process_pdf,
        db,
        original_filename=file.filename or "document.pdf",
        content=content,
        category=category,
        uploaded_by_user_id=admin_user.id,
        replace_existing=replace_existing,
        auto_index=auto_index,
    )


@router.get(
    "/documents",
    response_model=DocumentListResponse,
    summary="List uploaded documents and vectorization status (Admin only)",
)
def list_documents(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentListResponse:
    return rag_service.list_documents(db)


@router.get(
    "/documents/{document_id}",
    response_model=DocumentResponse,
    summary="Get document metadata and vectorization status (Admin only)",
)
def get_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentResponse:
    return rag_service.get_document(db, document_id=document_id)


@router.post(
    "/documents/{document_id}/reindex",
    response_model=DocumentResponse,
    summary="Re-extract, re-split, and update FAISS vectors for a document (Admin only)",
)
def reindex_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentResponse:
    return rag_service.reindex_document(db, document_id=document_id)


@router.delete(
    "/documents/{document_id}",
    summary="Delete a document and remove its vectors from FAISS (Admin only)",
)
def delete_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> dict[str, int | str]:
    return rag_service.delete_document(db, document_id=document_id)


@router.get(
    "/analytics",
    summary="Fetch interactive dashboard analytics metrics (Admin only)",
)
def get_admin_analytics(
    period: str = Query(default="7d", pattern="^(today|7d|30d|all)$"),
    channel: str = Query(default="all", pattern="^(all|whatsapp|store)$"),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    rag_status = rag_service.get_status(db)
    return build_admin_analytics(
        db,
        period=period,
        channel=channel,
        indexed_vectors=rag_status.indexed_vectors,
    )


@router.get(
    "/operations",
    summary="List Talent Bank candidates, 2h receiving schedule, store reservations, and exchanges (Admin only)",
)
def get_admin_operations(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
) -> dict[str, Any]:
    candidates = db.scalars(
        select(Candidate).order_by(Candidate.created_at.desc(), Candidate.id.desc()).limit(50)
    ).all()
    deliveries = db.scalars(
        select(Delivery).order_by(Delivery.scheduled_start.desc(), Delivery.id.desc()).limit(50)
    ).all()
    reservations = (
        db.scalars(
            select(Reservation)
            .options(joinedload(Reservation.product))
            .order_by(Reservation.created_at.desc(), Reservation.id.desc())
            .limit(50)
        )
        .unique()
        .all()
    )
    exchanges = db.scalars(
        select(ExchangeRequest)
        .order_by(ExchangeRequest.created_at.desc(), ExchangeRequest.id.desc())
        .limit(50)
    ).all()

    return {
        "counts": {
            "candidates": len(candidates),
            "deliveries": len(deliveries),
            "reservations": len(reservations),
            "exchanges": len(exchanges),
        },
        "candidates": [
            {
                "id": c.id,
                "full_name": c.full_name,
                "age": (c.interview_answers_json or {}).get("age"),
                "position_applied": c.position_applied,
                "experience": c.experience_summary or "",
                "disc_profile": c.disc_profile or "-",
                "enneagram_profile": c.enneagram_profile or "-",
                "status": c.status,
                "created_at": c.created_at.isoformat() if c.created_at else None,
            }
            for c in candidates
        ],
        "deliveries": [
            {
                "id": d.id,
                "date": d.scheduled_start.strftime("%d/%m/%Y") if d.scheduled_start else "-",
                "window": (
                    f"{d.scheduled_start.strftime('%H:%M')} - {d.scheduled_end.strftime('%H:%M')}"
                    if d.scheduled_start and d.scheduled_end
                    else "-"
                ),
                "status": d.status,
                "supplier_email": d.supplier_email,
                "google_event_id": d.google_event_id,
                "google_event_link": d.google_event_link,
                "google_sync_status": d.google_sync_status,
                "notes": d.notes or d.address,
            }
            for d in deliveries
        ],
        "reservations": [
            {
                "id": r.id,
                "reservation_code": r.reservation_code,
                "product_name": r.product.name if r.product else f"Produto #{r.product_id}",
                "product_sku": r.product.sku if r.product else "-",
                "quantity": r.quantity,
                "status": r.status,
                "notes": r.notes or "Retirada e pagamento na loja",
            }
            for r in reservations
        ],
        "exchanges": [
            {
                "id": e.id,
                "protocol": e.protocol,
                "product_description": e.product_description or "-",
                "reason": e.reason,
                "status": e.status,
                "notes": e.notes or e.defect_description,
            }
            for e in exchanges
        ],
    }


@router.get(
    "/rag/status",
    response_model=RagStatusResponse,
    summary="Inspect FAISS index and knowledge base metrics (Admin only)",
)
def get_rag_status(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> RagStatusResponse:
    return rag_service.get_status(db)


@router.post(
    "/rag/search",
    response_model=RagSearchResponse,
    summary="Run semantic search against FAISS and inspect metadata/scores (Admin only)",
)
def search_knowledge_base(
    payload: RagSearchRequest,
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> RagSearchResponse:
    return rag_service.semantic_search(
        query=payload.query,
        k=payload.k,
        category=payload.category,
        document_id=payload.document_id,
    )


@router.post(
    "/rag/query",
    response_model=RagQueryResponse,
    summary="Test end-to-end RAG Q&A with source citations (Admin only)",
)
def query_knowledge_base(
    payload: RagQueryRequest,
    _admin_user: User = Depends(require_admin),
    rag_service: RagService = Depends(get_rag_service),
) -> RagQueryResponse:
    return rag_service.answer_question(
        question=payload.question,
        k=payload.k,
        category=payload.category,
        document_id=payload.document_id,
        structured=payload.structured,
    )
