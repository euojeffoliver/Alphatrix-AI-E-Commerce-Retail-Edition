"""Ponto de entrada FastAPI e montagem dos servicos da plataforma ALPHATRIX."""

from __future__ import annotations

import asyncio
import ipaddress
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
from app.core.cache.redis_factory import create_redis_client
from app.core.observability import init_observability
from app.core.storage.factory import build_object_storage
from app.core.workers.queue import build_job_queue
from app.database.session import DatabaseManager, create_database_manager
from app.services.auth_service import bootstrap_initial_admin
from app.exceptions import register_exception_handlers
from app.logging_config import configure_logging
from app.routes import admin_rag as admin_rag_routes
from app.routes import auth as auth_routes
from app.routes import cart as cart_routes
from app.routes import catalog as catalog_routes
from app.routes import chat as chat_routes
from app.routes import foundation as foundation_routes
from app.routes import health as health_routes
from app.routes import integrations as integrations_routes
from app.routes import multimodal as multimodal_routes
from app.routes import orders as order_routes
from app.routes import web as web_routes
from app.routes import webhooks as webhook_routes
from app.routes import website_branding as website_branding_routes
from app.routes import website_manager as website_manager_routes
from app.agents.chat_service import ChatService
from app.agents.session_memory import InMemoryTTLSessionStore, RedisSessionMemoryStore
from app.rag.rag_service import RagService
from app.services.multimodal_service import MultimodalService
from app.services.rate_limiter import (
    RateLimiter,
    RedisSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
)

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Instancia a aplicacao FastAPI com estado isolado (facilita testes e reload)."""
    resolved_settings = settings or get_settings()
    db_manager: DatabaseManager = create_database_manager(resolved_settings)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(resolved_settings.log_level)
        resolved_settings.ensure_directories()
        should_auto_create = (
            resolved_settings.auto_create_schema
            if resolved_settings.auto_create_schema is not None
            else not (
                resolved_settings.app_env == "production"
                and (db_manager.dialect != "sqlite" or resolved_settings.worker_mode == "redis")
            )
        )
        db_manager.init_db(auto_create=should_auto_create)
        with db_manager.session_factory() as session:
            bootstrap_initial_admin(session, resolved_settings)

        reaper_task: asyncio.Task[None] | None = None
        if resolved_settings.app_env != "testing":
            async def _reservation_reaper_loop() -> None:
                from app.services.operations_service import (
                    expire_overdue_reservations,
                    notify_expiring_reservations,
                )

                while True:
                    try:
                        await asyncio.sleep(15.0)
                        with db_manager.session_factory() as reaper_db:
                            expire_overdue_reservations(reaper_db, commit=True)
                            notify_expiring_reservations(reaper_db, settings=resolved_settings)
                    except asyncio.CancelledError:
                        break
                    except Exception as exc:
                        logger.warning("Erro ao expirar reservas vencidas em segundo plano: %s", exc)

            reaper_task = asyncio.create_task(_reservation_reaper_loop())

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
            if reaper_task is not None:
                reaper_task.cancel()
                try:
                    await reaper_task
                except asyncio.CancelledError:
                    pass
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
    redis_client = create_redis_client(resolved_settings)
    object_storage = build_object_storage(resolved_settings)
    memory_store = (
        RedisSessionMemoryStore(
            redis_client,
            ttl_seconds=resolved_settings.chat_memory_ttl_seconds,
            max_messages=resolved_settings.chat_memory_max_messages,
        )
        if redis_client is not None
        else InMemoryTTLSessionStore(
            ttl_seconds=resolved_settings.chat_memory_ttl_seconds,
            max_messages=resolved_settings.chat_memory_max_messages,
        )
    )
    rag_service = RagService(settings=resolved_settings)
    chat_service = ChatService(
        settings=resolved_settings,
        rag_service=rag_service,
        memory_store=memory_store,
    )
    multimodal_service = MultimodalService(
        settings=resolved_settings,
        chat_service=chat_service,
    )
    application.state.settings = resolved_settings
    application.state.db_manager = db_manager
    application.state.redis_client = redis_client
    application.state.object_storage = object_storage
    application.state.job_queue = build_job_queue(resolved_settings, redis_client=redis_client)
    application.state.observability = init_observability(resolved_settings, application)
    application.state.rag_service = rag_service
    application.state.chat_service = chat_service
    application.state.multimodal_service = multimodal_service
    rate_limiter: RateLimiter = (
        RedisSlidingWindowRateLimiter(
            redis_client,
            max_requests_per_minute=resolved_settings.rate_limit_requests_per_minute,
        )
        if redis_client is not None
        else SlidingWindowRateLimiter(
            max_requests_per_minute=resolved_settings.rate_limit_requests_per_minute
        )
    )
    application.state.rate_limiter = rate_limiter

    _rate_limited_prefixes = (
        "/api/v1/auth/login",
        "/api/v1/auth/register",
        "/api/v1/auth/setup-admin",
        "/api/v1/auth/2fa",
        "/api/v1/admin/website/branding/unlock-2fa",
        "/api/v1/admin/store/settings",
        "/api/v1/admin/website/themes/",
        "/api/v1/cart/items",
        "/api/v1/checkout",
        "/api/v1/chat/",
        "/api/v1/deliveries/schedule",
        "/api/v1/admin/documents/upload",
        "/api/v1/admin/rag/query",
        "/api/v1/admin/rag/search",
        "/api/v1/multimodal/tts",
    )
    _auth_strict_prefixes = (
        "/api/v1/auth/login",
        "/api/v1/auth/2fa",
        "/api/v1/admin/website/branding/unlock-2fa",
    )
    from app.services.totp_service import reset_all_attempt_locks

    reset_all_attempt_locks()
    auth_rate_limiter: RateLimiter = (
        RedisSlidingWindowRateLimiter(
            redis_client,
            max_requests_per_minute=min(30, resolved_settings.rate_limit_requests_per_minute),
        )
        if redis_client is not None
        else SlidingWindowRateLimiter(
            max_requests_per_minute=min(30, resolved_settings.rate_limit_requests_per_minute)
        )
    )
    application.state.auth_rate_limiter = auth_rate_limiter
    _allowed_app_domain = (resolved_settings.app_domain or "").strip().lower()

    def _resolve_client_ip(req: Request) -> str:
        peer = req.client.host if req.client else "unknown"
        if not resolved_settings.trusted_proxy_headers:
            return peer
        try:
            peer_ip = ipaddress.ip_address(peer)
            is_trusted_peer = peer_ip.is_private or peer_ip.is_loopback
        except ValueError:
            is_trusted_peer = False
        if not is_trusted_peer:
            return peer
        real_ip = (req.headers.get("X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        fwd = (req.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return fwd[:64] if fwd else peer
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
        request_host = (request.headers.get("Host") or "").lower()
        request_hostname = request_host.split(":", 1)[0]

        # Valida cabecalho Host em TODOS os metodos em producao (evita Host Header Injection em OAuth/GET)
        if (
            resolved_settings.app_env == "production"
            and _allowed_app_domain
            and request_hostname
            and request_hostname != _allowed_app_domain
        ):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                headers={"X-Request-ID": request_id, "X-Content-Type-Options": "nosniff"},
                content={
                    "error": {
                        "code": "UNTRUSTED_HOST_HEADER",
                        "message": "Invalid Host header for configured domain",
                        "details": {},
                        "request_id": request_id,
                    }
                },
            )

        # Bloqueia requisicoes cross-origin, Origin: null, Sec-Fetch-Site: cross-site e Referer cross-site
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            origin = (request.headers.get("Origin") or "").strip()
            if origin:
                origin_host = (urlparse(origin).netloc or "").lower()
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
            elif not path.startswith("/api/v1/webhooks/"):
                sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
                referer = (request.headers.get("Referer") or "").strip()
                referer_host = (urlparse(referer).netloc or "").lower() if referer else ""
                if sec_fetch_site == "cross-site" or (
                    referer_host and request_host and referer_host != request_host
                ):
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

        # Aplica rate limit dedicado mais restrito em autenticacao/2FA fora do modo de testes e geral nas demais rotas
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and any(
            path.startswith(p) for p in _rate_limited_prefixes
        ):
            client_host = _resolve_client_ip(request)
            is_auth_route = any(path.startswith(p) for p in _auth_strict_prefixes)
            active_limiter = (
                auth_rate_limiter
                if (is_auth_route and resolved_settings.app_env != "testing")
                else rate_limiter
            )
            allowed, retry_after = active_limiter.check(f"{client_host}:{path}")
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
        # Swagger precisa de scripts inline proprios; nas demais rotas mantemos CSP restrita salvo override mais estrito
        if not path.startswith(("/docs", "/redoc")) and "Content-Security-Policy" not in response.headers:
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
    application.include_router(foundation_routes.router)
    application.include_router(catalog_routes.router)
    application.include_router(website_branding_routes.router)
    application.include_router(website_manager_routes.router)
    application.include_router(website_manager_routes.storage_public_router)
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
