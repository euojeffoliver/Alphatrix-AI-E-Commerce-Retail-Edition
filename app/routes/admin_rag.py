"""Rotas administrativas para upload de PDFs, vetorizacao FAISS e testes na base de conhecimento.

Todos os endpoints exigem autenticacao de administrador via `require_admin`.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.core.audit import record_audit_log
from app.database.models import (
    Candidate,
    Customer,
    Delivery,
    ExchangeRequest,
    MercadoPagoConnection,
    NotificationDispatchLog,
    Order,
    Product,
    Reservation,
    StoreSettings,
    User,
    WuzapiConfig,
)
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.deps import require_permission
from pydantic import BaseModel, Field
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
        auto_index=auto_index,
    )


@router.get(
    "/documents",
    response_model=DocumentListResponse,
    summary="List uploaded documents and vectorization status (Admin only)",
)
def list_documents(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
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
    _admin_user: User = Depends(require_permission("rag.manage")),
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
    _admin_user: User = Depends(require_permission("rag.manage")),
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
    _admin_user: User = Depends(require_permission("rag.manage")),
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


@router.get(
    "/operations",
    summary="List Talent Bank candidates, 2h receiving schedule, store reservations, and exchanges (Admin only)",
)
def get_admin_operations(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("operations.read")),
) -> dict[str, Any]:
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
        "reservation_ttl_minutes": reservation_ttl_minutes,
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
                "customer_name": r.customer_name,
                "customer_phone": r.customer_phone,
                "payment_method": r.payment_method,
                "quantity": r.quantity,
                "status": r.status,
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


@router.get(
    "/rag/status",
    response_model=RagStatusResponse,
    summary="Inspect FAISS index and knowledge base metrics (Admin only)",
)
def get_rag_status(
    db: Session = Depends(get_db),
    _admin_user: User = Depends(require_permission("rag.manage")),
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
    _admin_user: User = Depends(require_permission("rag.manage")),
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


_ORDER_STATUS_LABELS: dict[str, str] = {
    "pending": "Pendente",
    "confirmed": "Confirmado",
    "preparing": "Em separação",
    "shipped": "Saiu para entrega",
    "delivered": "Entregue",
    "cancelled": "Cancelado",
}


class AdminOrderStatusUpdateRequest(BaseModel):
    status: str = Field(..., pattern="^(pending|confirmed|preparing|shipped|delivered|cancelled)$")
    notify_customer: bool = True


@router.get(
    "/health-overview",
    summary="Onboarding checklist, integration health badges, and real ecosystem KPIs (Admin only)",
)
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

    whatsapp_configured = bool(wuzapi_row and wuzapi_row.base_url)
    whatsapp_connected = bool(wuzapi_row and (wuzapi_row.logged_in or wuzapi_row.connected))
    whatsapp_status = (
        "connected"
        if whatsapp_connected
        else ("configured" if whatsapp_configured else "not_configured")
    )
    mp_configured = bool(mp_row and mp_row.is_active)
    gemini_configured = bool(settings.is_gemini_configured)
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
            "gemini_configured": gemini_configured,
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


@router.patch(
    "/orders/{order_number}/status",
    summary="Update order status and optionally notify the customer on WhatsApp (Admin only)",
)
def update_admin_order_status(
    order_number: str,
    payload: AdminOrderStatusUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_permission("operations.write")),
) -> dict[str, Any]:
    from app.services.wuzapi_service import build_wuzapi_client_from_db

    order = db.scalar(select(Order).where(Order.order_number == order_number.strip()))
    if order is None:
        raise ResourceNotFoundError(f"Pedido '{order_number}' não encontrado.")

    target_status = payload.status.strip().lower()
    if target_status not in _ORDER_STATUS_LABELS:
        raise DomainValidationError("Status de pedido inválido.")

    previous_status = order.status
    order.status = target_status
    db.add(order)

    record_audit_log(
        db,
        action="order.status_updated",
        entity_type="order",
        entity_id=order.order_number,
        actor_user=admin_user,
        actor_channel="admin_web",
        before_data={"status": previous_status},
        after_data={"status": target_status},
    )
    db.commit()

    notified = False
    notify_detail = "skipped"
    if payload.notify_customer and previous_status != target_status:
        customer = db.scalar(select(Customer).where(Customer.id == order.customer_id)) if order.customer_id else None
        phone = (customer.phone or "").strip() if customer else ""
        if phone:
            status_label = _ORDER_STATUS_LABELS[target_status]
            msg = (
                "ATUALIZACAO DO SEU PEDIDO\n"
                f"Pedido: {order.order_number}\n"
                f"Novo status: {status_label}\n"
                "Qualquer duvida, responda por aqui ou fale com o atendimento da loja."
            )
            try:
                transport = getattr(request.app.state, "wuzapi_http_transport", None)
                client, _cfg = build_wuzapi_client_from_db(db, get_settings(), transport=transport)
                if client is None:
                    notify_detail = "wuzapi_not_configured"
                else:
                    client.send_text_message(phone=phone, body=msg)
                    notified = True
                    notify_detail = "sent"
            except Exception as exc:
                notify_detail = str(exc)[:180]
            db.add(
                NotificationDispatchLog(
                    event_type="order_status_update",
                    department="cliente",
                    reference_code=order.order_number,
                    recipient_phone=phone,
                    recipient_name=(customer.name if customer and customer.name else "Cliente"),
                    message=msg,
                    status="sent" if notified else "failed",
                    error_message=None if notified else notify_detail,
                )
            )
            db.commit()
        else:
            notify_detail = "missing_customer_phone"

    return {
        "order_number": order.order_number,
        "previous_status": previous_status,
        "status": order.status,
        "status_label": _ORDER_STATUS_LABELS[order.status],
        "customer_notified": notified,
        "notify_detail": notify_detail,
    }
