"""Liga e desliga da loja: banco, primeiro administrador, tarefas de fundo e envio de avisos."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from fastapi import FastAPI

from app.config import Settings
from app.core.event_log import start_event_log, stop_event_log
from app.database.session import DatabaseManager
from app.logging_config import configure_logging, redact_sensitive_text
from app.services.ai_models_service import apply_stored, close_interrupted_switch
from app.services.ai_usage_service import flush_usage
from app.services.auth_service import bootstrap_initial_admin, has_admin_user
from app.services.inbound_message_queue import resume_waiting_messages
from app.services.mercadopago_connection import run_mercadopago_maintenance
from app.services.mercadopago_service import expire_unpaid_online_orders
from app.services.notice_pace import is_paced
from app.services.notice_sender import NoticeSender
from app.services.operations_service import expire_overdue_reservations, notify_expiring_reservations
from app.services.refund_service import finish_interrupted_refunds
from app.services.staff_notifications import retry_pending_notifications
from app.services.store_maintenance import run_store_maintenance
from app.services.wuzapi_service import keep_signing_key

logger = logging.getLogger(__name__)

_MAINTENANCE_SECONDS = 15.0


def _creates_schema(settings: Settings, db_manager: DatabaseManager) -> bool:
    """Em producao quem cria as tabelas e o Alembic, a nao ser que a configuracao diga o contrario."""
    if settings.auto_create_schema is not None:
        return settings.auto_create_schema
    return settings.app_env != "production" or (
        db_manager.dialect == "sqlite" and settings.worker_mode != "redis"
    )


def _prepare_store(settings: Settings, db_manager: DatabaseManager) -> None:
    db_manager.init_db(auto_create=_creates_schema(settings, db_manager))
    with db_manager.session_factory() as db:
        bootstrap_initial_admin(db, settings)
        if settings.admin_setup_code_required and not settings.setup_code and not has_admin_user(db):
            logger.warning("ADMIN_SETUP_CODE ausente: ninguem consegue criar o primeiro ADM pela tela.")
    if settings.app_env == "production":
        if not settings.data_encryption_key_list:
            logger.warning("DATA_ENCRYPTION_KEYS_FILE ausente: os segredos do banco dependem do SECRET_KEY.")
        if not settings.is_owner_email_configured:
            logger.warning("PAYMENT_OWNER_EMAIL/SMTP ausentes: a conta do Mercado Pago nao podera ser trocada.")
    with db_manager.session_factory() as db:
        apply_stored(db, settings)
        close_interrupted_switch(db)


def _run_maintenance(application: FastAPI, settings: Settings, db_manager: DatabaseManager) -> None:
    """Uma rodada: reservas e pedidos vencidos, estornos parados, Mercado Pago e avisos pendentes."""
    with db_manager.session_factory() as db:
        expire_overdue_reservations(db, commit=True)
        expire_unpaid_online_orders(db, settings)
        notify_expiring_reservations(db, settings=settings)
    with db_manager.session_factory() as db:
        finish_interrupted_refunds(db, settings)
        run_mercadopago_maintenance(db, settings)
        run_store_maintenance(db, settings, rag_service=application.state.rag_service)
        # Com Redis quem reenvia e o worker; os dois juntos duplicariam a mensagem
        if not settings.redis_url:
            retry_pending_notifications(db, settings=settings)


def _keep_signing_key(settings: Settings, db_manager: DatabaseManager) -> bool:
    with db_manager.session_factory() as db:
        return keep_signing_key(db, settings)


async def _maintenance_loop(application: FastAPI, settings: Settings, db_manager: DatabaseManager) -> None:
    sign_again_at = 0.0
    while True:
        try:
            await asyncio.sleep(_MAINTENANCE_SECONDS)
            # Em thread: usa o banco, envia mensagens e chama a API, o que travaria a loja
            if time.monotonic() >= sign_again_at:
                sign_again_at = time.monotonic() + 300
                if await asyncio.to_thread(_keep_signing_key, settings, db_manager):
                    sign_again_at += 3300
            await asyncio.to_thread(_run_maintenance, application, settings, db_manager)
            await resume_waiting_messages(application)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            # Qualquer outro erro aqui pararia todas as tarefas de fundo ate reiniciar a loja
            logger.warning(
                "Erro ao expirar reservas vencidas em segundo plano (%s): %s",
                type(exc).__name__,
                redact_sensitive_text(str(exc))[:180],
            )


async def _stop_task(task: asyncio.Task[None]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def build_lifespan(
    settings: Settings, db_manager: DatabaseManager
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        settings.ensure_directories()
        event_log = start_event_log(settings)
        _prepare_store(settings, db_manager)

        maintenance: asyncio.Task[None] | None = None
        notice_sender: NoticeSender | None = None
        if settings.app_env != "testing":
            maintenance = asyncio.create_task(_maintenance_loop(application, settings, db_manager))
            # Com Redis quem envia os avisos e o worker
            if is_paced(settings) and not settings.redis_url:
                notice_sender = NoticeSender(db_manager.session_factory, settings)
                notice_sender.start()

        logger.info(
            "Starting %s v%s (env=%s, db_dialect=%s, gemini_configured=%s)",
            settings.app_name,
            settings.app_version,
            settings.app_env,
            db_manager.dialect,
            settings.is_gemini_configured,
        )
        try:
            yield
        finally:
            if maintenance is not None:
                await _stop_task(maintenance)
            if notice_sender is not None:
                await asyncio.to_thread(notice_sender.stop)
            with db_manager.session_factory() as db:
                flush_usage(db)
            db_manager.dispose()
            logger.info("Shutdown complete for %s", settings.app_name)
            stop_event_log(event_log)

    return lifespan
