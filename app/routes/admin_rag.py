"""Rotas administrativas para upload de PDFs, vetorizacao FAISS e testes na base de conhecimento.

Todos os endpoints exigem autenticacao de administrador via `require_admin`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.database.models import (
    Candidate,
    Delivery,
    ExchangeRequest,
    MercadoPagoConnection,
    Order,
    Product,
    Reservation,
    StoreSettings,
    User,
    WuzapiConfig,
)
from app.database.session import get_db
from app.routes.deps import require_permission
from sqlalchemy import func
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
from app.services.llm_factory import is_chat_configured
from app.services.analytics_service import build_admin_analytics
from app.services.upload_security import read_upload_bounded
from app.services.whatsapp_cloud_service import is_cloud_connected

logger = logging.getLogger(__name__)
from app.timezone_utils import to_brasilia

router = APIRouter(prefix="/api/v1/admin", tags=["Admin RAG & Documents"])


def get_rag_service(request: Request) -> RagService:
    return request.app.state.rag_service


@router.post("/documents/upload", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED)
async def upload_document(
    file: UploadFile = File(..., description="PDF file containing catalog, rules, or manuals"),
    category: str = Form(default="politicas", max_length=64),
    replace_existing: bool = Form(default=False),
    replaces_document_id: int | None = Form(default=None, gt=0),
    auto_index: bool = Form(default=True),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_permission("rag.manage")),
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
        replaces_document_id=replaces_document_id,
        auto_index=auto_index,
    )


@router.get("/documents", response_model=DocumentListResponse)
def list_documents(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentListResponse:
    return rag_service.list_documents(db)


@router.get("/documents/{document_id}", response_model=DocumentResponse)
def get_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentResponse:
    return rag_service.get_document(db, document_id=document_id)


@router.post("/documents/{document_id}/reindex", response_model=DocumentResponse)
def reindex_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> DocumentResponse:
    return rag_service.reindex_document(db, document_id=document_id)


@router.delete("/documents/{document_id}")
def delete_document(
    document_id: int,
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> dict[str, int | str]:
    return rag_service.delete_document(db, document_id=document_id)


@router.get("/analytics")
def get_admin_analytics(
    period: str = Query(default="7d", pattern="^(today|7d|30d|all)$"),
    channel: str = Query(default="all", pattern="^(all|whatsapp|store)$"),
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("operations.read")),
    rag_service: RagService = Depends(get_rag_service),
) -> dict[str, Any]:
    rag_status = rag_service.get_status(db)
    return build_admin_analytics(
        db,
        period=period,
        channel=channel,
        indexed_vectors=rag_status.indexed_vectors,
    )


@router.get("/operations")
def get_admin_operations(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    """Tela de operacao: os 50 recebimentos, reservas, trocas e candidatos mais recentes."""
    from app.services.operations_service import (
        expire_overdue_reservations,
        get_configured_reservation_ttl_minutes,
    )

    expire_overdue_reservations(db, commit=True)
    reservation_ttl_minutes = get_configured_reservation_ttl_minutes(db)
    candidates = db.scalars(
        select(Candidate).order_by(Candidate.created_at.desc(), Candidate.id.desc()).limit(50)
    ).all()
    deliveries = db.scalars(
        select(Delivery).where(Delivery.kind == "delivery").order_by(Delivery.scheduled_start.desc(), Delivery.id.desc()).limit(50)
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
        "reservation_ttl_minutes": reservation_ttl_minutes,
        "candidates": [
            {
                "id": c.id,
                "full_name": c.full_name,
                "email": c.email,
                "phone": c.phone,
                "position_applied": c.position_applied,
                "experience": c.experience_summary or "",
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
                "customer_name": r.customer_name,
                "customer_phone": r.customer_phone,
                "payment_method": r.payment_method,
                "quantity": r.quantity,
                "status": r.status,
                "fulfillment": r.fulfillment,
                "until": to_brasilia(r.expires_at).strftime("%d/%m/%Y às %H:%M") if r.expires_at else None,
                "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                "notes": r.notes or "Reserva avulsa na loja",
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


@router.get("/rag/status", response_model=RagStatusResponse)
def get_rag_status(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> RagStatusResponse:
    return rag_service.get_status(db)


@router.post("/rag/search", response_model=RagSearchResponse)
def search_knowledge_base(
    payload: RagSearchRequest,
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> RagSearchResponse:
    return rag_service.semantic_search(
        query=payload.query,
        k=payload.k,
        category=payload.category,
        document_id=payload.document_id,
    )


@router.post("/rag/query", response_model=RagQueryResponse)
def query_knowledge_base(
    payload: RagQueryRequest,
    _admin_user: User = Depends(require_permission("rag.manage")),
    rag_service: RagService = Depends(get_rag_service),
) -> RagQueryResponse:
    return rag_service.answer_question(
        question=payload.question,
        k=payload.k,
        category=payload.category,
        document_id=payload.document_id,
        structured=payload.structured,
    )


@router.get("/health-overview")
def get_admin_health_overview(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
    settings = get_settings()
    store_row = db.scalar(select(StoreSettings).limit(1))
    wuzapi_row = db.scalar(select(WuzapiConfig).limit(1))
    mp_row = db.scalar(select(MercadoPagoConnection).limit(1))

    products_count = int(db.scalar(select(func.count(Product.id))) or 0)
    reservations_total = int(db.scalar(select(func.count(Reservation.id))) or 0)
    exchanges_total = int(db.scalar(select(func.count(ExchangeRequest.id))) or 0)
    orders_total = int(db.scalar(select(func.count(Order.id))) or 0)

    cloud_connected = is_cloud_connected(db, settings)
    whatsapp_configured = cloud_connected or bool(wuzapi_row and wuzapi_row.base_url)
    whatsapp_connected = cloud_connected or bool(
        wuzapi_row and (wuzapi_row.logged_in or wuzapi_row.connected)
    )
    whatsapp_status = (
        "connected"
        if whatsapp_connected
        else ("configured" if whatsapp_configured else "not_configured")
    )
    mp_configured = bool(mp_row and mp_row.is_active)
    branding_configured = bool(store_row and (store_row.store_name or "").strip())

    steps = [
        {"key": "branding", "label": "Identidade & Tema", "done": branding_configured, "tab": "website"},
        {"key": "whatsapp", "label": "Conectar WhatsApp", "done": whatsapp_connected or whatsapp_configured, "tab": "integrations"},
        {"key": "mercadopago", "label": "Conectar Mercado Pago", "done": mp_configured, "tab": "integrations"},
        {"key": "product", "label": "Cadastrar 1º Produto", "done": products_count > 0, "tab": "products"},
    ]

    return {
        "integrations": {
            "whatsapp_configured": whatsapp_configured,
            "whatsapp_connected": whatsapp_connected,
            "whatsapp_status": whatsapp_status,
            "mercadopago_configured": mp_configured,
            "ai_configured": is_chat_configured(settings),
        },
        "onboarding": {
            "completed": sum(1 for s in steps if s["done"]),
            "total": len(steps),
            "steps": steps,
        },
        "ecosystem_kpis": {
            "products_count": products_count,
            "orders_total": orders_total,
            "reservations_total": reservations_total,
            "exchanges_total": exchanges_total,
        },
    }
