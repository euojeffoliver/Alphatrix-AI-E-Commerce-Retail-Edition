"""Loop dedicado do worker Redis (executavel via `python -m app.core.workers.runner`)."""

from __future__ import annotations

import logging
import signal
import time
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.cache.redis_factory import create_redis_client
from app.core.storage.base import ObjectStorage
from app.core.storage.factory import build_object_storage
from app.core.event_log import start_event_log
from app.core.workers.queue import AI_JOBS_QUEUE_KEY, publish_worker_heartbeat, reconcile_queued_ai_jobs
from app.core.workers.tasks import execute_job_by_id
from app.database.session import create_database_manager
from app.logging_config import configure_logging
from app.services.mercadopago_connection import run_mercadopago_maintenance
from app.services.mercadopago_service import expire_unpaid_online_orders
from app.services.multimodal_service import prune_expired_uploads_throttled
from app.services.notice_pace import is_paced
from app.services.notice_sender import NoticeSender
from app.services.operations_service import expire_overdue_reservations
from app.services.refund_service import finish_interrupted_refunds
from app.services.staff_notifications import retry_pending_notifications
from app.services.store_maintenance import run_store_maintenance

logger = logging.getLogger(__name__)


def process_next_redis_job(
    db_factory: Callable[[], Session],
    *,
    redis_client: Any,
    storage: ObjectStorage,
    settings: Settings,
    timeout_seconds: int = 2,
    vision_provider: Any | None = None,
    copy_provider: Any | None = None,
    image_provider: Any | None = None,
    whatsapp_sender: Any | None = None,
) -> dict[str, Any] | None:
    """Pega a proxima tarefa da fila e executa."""
    job_id_raw: Any = None
    if hasattr(redis_client, "brpop"):
        popped = redis_client.brpop(AI_JOBS_QUEUE_KEY, timeout=timeout_seconds)
        if popped:
            job_id_raw = popped[1] if isinstance(popped, (tuple, list)) and len(popped) > 1 else popped
    else:
        job_id_raw = redis_client.rpop(AI_JOBS_QUEUE_KEY)

    if not job_id_raw:
        return None
    job_id = job_id_raw.decode("utf-8") if isinstance(job_id_raw, bytes) else str(job_id_raw)

    db = db_factory()
    try:
        return execute_job_by_id(
            db,
            job_id,
            storage=storage,
            settings=settings,
            raise_on_error=False,
            vision_provider=vision_provider,
            copy_provider=copy_provider,
            image_provider=image_provider,
            whatsapp_sender=whatsapp_sender,
        )
    finally:
        db.close()


def run_worker_forever(settings: Settings | None = None) -> None:
    """Processo de fundo: executa a fila e, a cada 15 segundos, a manutencao da loja.

    Ao receber o sinal de parar, termina o que esta fazendo antes de sair.
    """
    cfg = settings or get_settings()
    configure_logging(cfg.log_level)
    start_event_log(cfg)
    db_manager = create_database_manager(cfg)
    should_auto_create = (
        cfg.auto_create_schema
        if cfg.auto_create_schema is not None
        else not (
            cfg.app_env == "production"
            and (db_manager.dialect != "sqlite" or cfg.worker_mode == "redis")
        )
    )
    db_manager.init_db(auto_create=should_auto_create)
    redis_client = create_redis_client(cfg)
    if redis_client is None:
        raise RuntimeError("Worker Redis requer REDIS_URL configurada e servidor Redis acessivel.")
    storage = build_object_storage(cfg)

    stopping = False

    def _handle_stop(signum: int, _frame: Any) -> None:
        nonlocal stopping
        logger.info("Worker received signal %s; shutting down cleanly.", signum)
        stopping = True

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    logger.info("ALPHATRIX AI Worker started (queue=%s)", AI_JOBS_QUEUE_KEY)
    last_hb = 0.0
    last_outbox = 0.0
    notice_sender = NoticeSender(db_manager.session_factory, cfg) if is_paced(cfg) else None
    if notice_sender is not None:
        notice_sender.start()
    try:
        while not stopping:
            now = time.monotonic()
            if now - last_hb >= max(5.0, cfg.worker_heartbeat_ttl_seconds / 3):
                publish_worker_heartbeat(redis_client, ttl_seconds=cfg.worker_heartbeat_ttl_seconds)
                last_hb = now
            if now - last_outbox >= 15.0:
                last_outbox = now
                outbox_db = db_manager.session_factory()
                try:
                    prune_expired_uploads_throttled(cfg.resolved_uploads_dir)
                    expire_overdue_reservations(outbox_db, commit=True)
                    expire_unpaid_online_orders(outbox_db, cfg)
                    finish_interrupted_refunds(outbox_db, cfg)
                    retry_pending_notifications(outbox_db, settings=cfg)
                    reconcile_queued_ai_jobs(outbox_db, redis_client=redis_client)
                    run_mercadopago_maintenance(outbox_db, cfg)
                    run_store_maintenance(outbox_db, cfg)
                except Exception as exc:
                    outbox_db.rollback()
                    logger.warning("Falha no reprocessamento do outbox de notificacoes: %s", exc)
                finally:
                    outbox_db.close()
            try:
                process_next_redis_job(
                    db_manager.session_factory,
                    redis_client=redis_client,
                    storage=storage,
                    settings=cfg,
                    timeout_seconds=2,
                )
            except Exception as exc:
                logger.exception("Unhandled error in worker loop: %s", exc)
                time.sleep(1.0)
    finally:
        if notice_sender is not None:
            notice_sender.stop()
        db_manager.dispose()


if __name__ == "__main__":
    run_worker_forever()
