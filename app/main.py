"""Ponto de entrada FastAPI e montagem dos servicos da plataforma AKITEM."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.database.session import DatabaseManager, create_database_manager
from app.services.auth_service import bootstrap_initial_admin
from app.exceptions import register_exception_handlers
from app.logging_config import configure_logging
from app.routes import admin_rag as admin_rag_routes
from app.routes import auth as auth_routes
from app.routes import cart as cart_routes
from app.routes import catalog as catalog_routes
from app.routes import chat as chat_routes
from app.routes import health as health_routes
from app.routes import integrations as integrations_routes
from app.routes import multimodal as multimodal_routes
from app.routes import orders as order_routes
from app.routes import web as web_routes
from app.routes import webhooks as webhook_routes
from app.agents.chat_service import ChatService
from app.rag.rag_service import RagService
from app.services.multimodal_service import MultimodalService
from app.services.rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Instancia a aplicacao FastAPI com estado isolado (facilita testes e reload)."""
    resolved_settings = settings or get_settings()
    db_manager: DatabaseManager = create_database_manager(resolved_settings)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(resolved_settings.log_level)
        resolved_settings.ensure_directories()
        db_manager.init_db()
        with db_manager.session_factory() as session:
            bootstrap_initial_admin(session, resolved_settings)
        logger.info(
            "Starting %s v%s (env=%s, db_dialect=%s, gemini_configured=%s)",
            resolved_settings.app_name,
            resolved_settings.app_version,
            resolved_settings.app_env,
            db_manager.dialect,
            resolved_settings.is_gemini_configured,
        )
        try:
            yield
        finally:
            db_manager.dispose()
            logger.info("Shutdown complete for %s", resolved_settings.app_name)

    hide_docs_in_prod = resolved_settings.app_env == "production" and not resolved_settings.debug

    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description=(
            "Plataforma de e-commerce inteligente com arquitetura multiagente "
            "(LangGraph + LangChain + Google Gemini), pipeline RAG com FAISS "
            "e processamento multimodal."
        ),
        debug=resolved_settings.debug,
        docs_url=None if hide_docs_in_prod else "/docs",
        redoc_url=None if hide_docs_in_prod else "/redoc",
        openapi_url=None if hide_docs_in_prod else "/openapi.json",
        lifespan=lifespan,
    )

    # Servicos principais ficam no app.state para compartilhar memoria e conexoes entre rotas
    rag_service = RagService(settings=resolved_settings)
    chat_service = ChatService(
        settings=resolved_settings,
        rag_service=rag_service,
    )
    multimodal_service = MultimodalService(
        settings=resolved_settings,
        chat_service=chat_service,
    )
    application.state.settings = resolved_settings
    application.state.db_manager = db_manager
    application.state.rag_service = rag_service
    application.state.chat_service = chat_service
    application.state.multimodal_service = multimodal_service
    rate_limiter = SlidingWindowRateLimiter(
        max_requests_per_minute=resolved_settings.rate_limit_requests_per_minute
    )
    application.state.rate_limiter = rate_limiter

    _rate_limited_prefixes = (
        "/api/v1/auth/login",
        "/api/v1/auth/register",
        "/api/v1/auth/setup-admin",
        "/api/v1/auth/2fa",
        "/api/v1/cart/items",
        "/api/v1/checkout",
        "/api/v1/chat/",
        "/api/v1/deliveries/schedule",
        "/api/v1/admin/documents/upload",
        "/api/v1/admin/rag/query",
        "/api/v1/admin/rag/search",
        "/api/v1/multimodal/tts",
    )
    _safe_request_id_re = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
    _strict_csp = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "media-src 'self' blob:; "
        "connect-src 'self'; "
        "font-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )

    @application.middleware("http")
    async def request_context_and_security_headers(
        request: Request,
        call_next,  # type: ignore[no-untyped-def]
    ) -> Response:
        raw_req_id = (request.headers.get("X-Request-ID") or "").strip()
        request_id = raw_req_id if _safe_request_id_re.match(raw_req_id) else str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()

        path = request.url.path

        # Bloqueia requisicoes cross-origin e iframes sandboxed (Origin: null) que alteram estado
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                origin_host = (urlparse(origin).netloc or "").lower()
                request_host = (request.headers.get("Host") or "").lower()
                is_null_origin = origin.lower() == "null"
                if is_null_origin or (origin_host and request_host and origin_host != request_host):
                    return JSONResponse(
                        status_code=status.HTTP_403_FORBIDDEN,
                        headers={"X-Request-ID": request_id, "X-Content-Type-Options": "nosniff"},
                        content={
                            "error": {
                                "code": "CSRF_ORIGIN_MISMATCH",
                                "message": "Cross-origin state-changing request rejected",
                                "details": {},
                                "request_id": request_id,
                            }
                        },
                    )

        # Aplica rate limit por IP+rota em endpoints sensiveis ou de custo de IA
        if request.method == "POST" and any(path.startswith(p) for p in _rate_limited_prefixes):
            client_host = request.client.host if request.client else "unknown"
            allowed, retry_after = rate_limiter.check(f"{client_host}:{path}")
            if not allowed:
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={
                        "Retry-After": str(retry_after),
                        "X-Request-ID": request_id,
                        "X-Content-Type-Options": "nosniff",
                    },
                    content={
                        "error": {
                            "code": "RATE_LIMIT_EXCEEDED",
                            "message": "Too many requests. Please wait and try again.",
                            "details": {"retry_after_seconds": retry_after},
                            "request_id": request_id,
                        }
                    },
                )

        response: Response = await call_next(request)

        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), geolocation=(), payment=(), microphone=(self)"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        # Swagger precisa de scripts inline proprios; nas demais rotas mantemos CSP restrita
        if not path.startswith(("/docs", "/redoc")):
            response.headers["Content-Security-Policy"] = _strict_csp
        # Evita navegador segurar CSS/JS desatualizado em desenvolvimento
        if path.startswith(("/static/css/", "/static/js/")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"

        logger.info(
            "%s %s -> %d (%.2fms, request_id=%s)",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            request_id,
        )
        return response

    register_exception_handlers(application)

    static_dir = Path(__file__).resolve().parent / "frontend" / "static"
    if static_dir.exists() and static_dir.is_dir():
        application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    application.include_router(health_routes.router)
    application.include_router(auth_routes.router)
    application.include_router(catalog_routes.router)
    application.include_router(cart_routes.router)
    application.include_router(order_routes.router)
    application.include_router(admin_rag_routes.router)
    application.include_router(integrations_routes.router)
    application.include_router(webhook_routes.router)
    application.include_router(chat_routes.router)
    application.include_router(multimodal_routes.router)
    application.include_router(web_routes.router)

    return application


app = create_app()
