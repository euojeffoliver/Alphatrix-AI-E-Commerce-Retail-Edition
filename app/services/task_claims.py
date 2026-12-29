"""Dois processos ao mesmo tempo: quem faz a tarefa unica e quem espera a vez."""

from __future__ import annotations

from sqlalchemy import func, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import WebhookProcessedEvent


def claim_task(db: Session, key: str) -> bool:
    """Verdadeiro so para o primeiro que pedir. Faz commit."""
    done = select(WebhookProcessedEvent.id).where(
        WebhookProcessedEvent.provider == "store_task", WebhookProcessedEvent.event_id == key[:128]
    )
    if db.scalar(done) is not None:
        return False
    db.add(WebhookProcessedEvent(provider="store_task", event_id=key[:128], payload_hash=""))
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        return False


def wait_turn(db: Session, key: str) -> None:
    """Segura quem usar a mesma chave ate o fim desta transacao."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
    else:
        # No SQLite, FOR UPDATE reserva a gravacao do banco inteiro (ver database/session.py)
        db.execute(select(literal(1)).with_for_update())
