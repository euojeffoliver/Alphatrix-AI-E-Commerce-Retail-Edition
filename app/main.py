"""Ponto de entrada FastAPI e montagem dos servicos da plataforma ALPHATRIX."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.agents.chat_service import ChatService
from app.agents.session_memory import InMemoryTTLSessionStore, RedisSessionMemoryStore
from app.config import Settings, get_settings
from app.core.cache.redis_factory import create_redis_client
from app.core.lifespan import build_lifespan
from app.core.observability import init_observability
from app.core.request_guard import BodyLimit, RequestGuard
from app.core.storage.factory import build_object_storage
from app.core.workers.queue import build_job_queue
from app.database.session import create_database_manager
from app.exceptions import register_exception_handlers
from app.rag.rag_service import RagService
from app.routes import account as account_routes
from app.routes import admin_accounts as admin_accounts_routes
from app.routes import admin_ai as admin_ai_routes
from app.routes import admin_ai_quality as admin_ai_quality_routes
from app.routes import admin_assistant as admin_assistant_routes
from app.routes import admin_orders as admin_orders_routes
from app.routes import admin_rag as admin_rag_routes
from app.routes import admin_store as admin_store_routes
from app.routes import auth as auth_routes
from app.routes import cart as cart_routes
from app.routes import catalog as catalog_routes
from app.routes import chat as chat_routes
from app.routes import courier as courier_routes
from app.routes import foundation as foundation_routes
from app.routes import health as health_routes
from app.routes import integrations as integrations_routes
from app.routes import multimodal as multimodal_routes
from app.routes import orders as order_routes
from app.routes import site_chat as site_chat_routes
from app.routes import staff_chat as staff_chat_routes
from app.routes import staff_order as staff_order_routes
from app.routes import web as web_routes
from app.routes import webhooks as webhook_routes
from app.routes import website_branding as website_branding_routes
from app.routes import website_manager as website_manager_routes
from app.routes import whatsapp_cloud as whatsapp_cloud_routes
from app.services.multimodal_service import MultimodalService
from app.services.rate_limiter import (
    RateLimiter,
    RedisSlidingWindowRateLimiter,
    SlidingWindowRateLimiter,
)
from app.services.totp_service import reset_all_attempt_locks

# A ordem importa: a primeira rota que combina com o endereco responde
_ROUTERS = (
    health_routes.router,
    auth_routes.router,
    foundation_routes.router,
    catalog_routes.router,
    website_branding_routes.router,
    website_manager_routes.router,
    site_chat_routes.router,
    website_manager_routes.storage_public_router,
    cart_routes.router,
    order_routes.router,
    admin_rag_routes.router,
    admin_orders_routes.router,
    courier_routes.router,
    staff_order_routes.router,
    staff_chat_routes.router,
    admin_ai_routes.router,
    admin_ai_quality_routes.router,
    admin_assistant_routes.router,
    admin_store_routes.router,
    account_routes.router,
    admin_accounts_routes.router,
    integrations_routes.router,
    whatsapp_cloud_routes.router,
    webhook_routes.router,
    chat_routes.router,
    multimodal_routes.router,
    web_routes.router,
)


def _build_limiter(redis_client: Any, per_minute: int) -> RateLimiter:
    if redis_client is not None:
        return RedisSlidingWindowRateLimiter(redis_client, max_requests_per_minute=per_minute)
    return SlidingWindowRateLimiter(max_requests_per_minute=per_minute)


def _attach_services(application: FastAPI, settings: Settings) -> None:
    """Os servicos ficam no app.state para as rotas dividirem memoria e conexoes."""
    redis_client = create_redis_client(settings)
    memory_limits = {
        "ttl_seconds": settings.chat_memory_ttl_seconds,
        "max_messages": settings.chat_memory_max_messages,
    }
    memory_store = (
        RedisSessionMemoryStore(redis_client, **memory_limits)
        if redis_client is not None
        else InMemoryTTLSessionStore(**memory_limits)
    )
    state = application.state
    state.settings = settings
    state.redis_client = redis_client
    state.object_storage = build_object_storage(settings)
    state.rag_service = RagService(settings=settings)
    state.chat_service = ChatService(
        settings=settings, rag_service=state.rag_service, memory_store=memory_store
    )
    state.multimodal_service = MultimodalService(settings=settings, chat_service=state.chat_service)
    state.job_queue = build_job_queue(settings, redis_client=redis_client)
    state.observability = init_observability(settings, application)
    per_minute = settings.rate_limit_requests_per_minute
    state.rate_limiter = _build_limiter(redis_client, per_minute)
    state.auth_rate_limiter = _build_limiter(redis_client, min(30, per_minute))


def create_app(settings: Settings | None = None) -> FastAPI:
    """Instancia a aplicacao FastAPI com estado isolado (facilita testes e reload)."""
    resolved_settings = settings or get_settings()
    db_manager = create_database_manager(resolved_settings)
    hide_docs = resolved_settings.app_env == "production" and not resolved_settings.debug
    application = FastAPI(
        title=resolved_settings.app_name,
        version=resolved_settings.app_version,
        description=(
            "Plataforma de e-commerce inteligente com arquitetura multiagente "
            "(LangGraph + LangChain + Google Gemini), pipeline RAG com FAISS "
            "e processamento multimodal."
        ),
        debug=resolved_settings.debug,
        docs_url=None if hide_docs else "/docs",
        redoc_url=None if hide_docs else "/redoc",
        openapi_url=None if hide_docs else "/openapi.json",
        lifespan=build_lifespan(resolved_settings, db_manager),
    )
    application.state.db_manager = db_manager
    _attach_services(application, resolved_settings)

    reset_all_attempt_locks()
    guard = RequestGuard(
        resolved_settings,
        limiter=application.state.rate_limiter,
        auth_limiter=application.state.auth_rate_limiter,
    )
    application.state.resolve_client_ip = guard.client_ip
    # 1 MB alem do maior arquivo aceito, para os outros campos do formulario
    application.add_middleware(BodyLimit, max_bytes=resolved_settings.max_upload_size_bytes + 1024 * 1024)
    application.middleware("http")(guard)
    register_exception_handlers(application)

    static_dir = Path(__file__).resolve().parent / "frontend" / "static"
    if static_dir.is_dir():
        application.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    for router in _ROUTERS:
        application.include_router(router)
    return application


app = create_app()
