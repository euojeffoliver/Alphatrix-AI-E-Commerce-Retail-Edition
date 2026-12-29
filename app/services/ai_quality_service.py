"""Acompanhamento da IA: passo a passo das mensagens, numeros de qualidade, problemas e limpeza.

Como no medidor de uso, os registros entram em uma fila e vao ao banco em lote, fora da transacao do atendimento.
"""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from statistics import median
import threading
from typing import Any, Final

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.turn_trace import CHECKS, Turn, current_turn, trace_turn
from app.database.base import as_utc
from app.database.models import (
    AITurnTrace,
    AIUsageEvent,
    Cart,
    CartItem,
    Conversation,
    HumanHandoff,
    Message,
    NotificationDispatchLog,
    WebhookProcessedEvent,
    WebSearchLog,
)
from app.exceptions import ConfigurationError, ExternalServiceError
from app.schemas.chat import ChatMessageResponse
from app.services.ai_usage_service import conversation_code, provider_of
from app.services.panel_settings_service import get_panel_setting

SETTING_KEY: Final = "ai_quality"
DEFAULTS: Final[dict[str, Any]] = {"alerts": True, "slow_seconds": 20, "keep_days": 90, "keep_conversations_days": 0}
# Gasto e pesquisas: um ano, com folga para comparar o mesmo mes
_KEEP_USAGE_DAYS: Final = 400
# Eventos: a marca de "ja respondido" e de "ja avisado" precisa durar mais que qualquer reenvio
_KEEP_EVENTS_DAYS: Final = 400
_KEEP_NOTICES_DAYS: Final = 180
_KEEP_VISITOR_CARTS_DAYS: Final = 90
_WINDOW: Final = timedelta(minutes=15)
_RECENT: Final = 30
_NEEDS_LOOK: Final = ("kept", "fixed", "rewritten", "blocked")
# Provas e testes do gestor falham de proposito e nao sao atendimento
_NOT_SERVICE: Final = ("teste_conexao", "avaliacao", "teste_de_ficha", "teste_ao_vivo", "tom_de_voz")

_pending: deque[dict[str, Any]] = deque(maxlen=2000)
_flush_lock = threading.Lock()


def _outcome(reply: ChatMessageResponse) -> str | None:
    """Como a mensagem terminou. None: a IA nao participou, como na conversa ja assumida pela equipe."""
    if reply.intent == "security_guardrail":
        return "refused"
    if reply.intent == "ai_unavailable":
        return "error"
    if reply.intent in {"human_takeover", "marketing_opt_out"}:
        return None
    return "human" if reply.requires_human_handoff else "answered"


@contextmanager
def recorded_turn(*, conversation_id: str | None, channel: str) -> Iterator[list[ChatMessageResponse]]:
    """Grava o passo a passo da mensagem. Quem usa coloca a resposta na lista recebida.

    Foto e audio sao lidos antes da conversa: ali o registro ja comecou, e o de dentro so participa dele.
    """
    if current_turn() is not None:
        yield []
        return
    with trace_turn() as turn:
        replies: list[ChatMessageResponse] = []
        try:
            yield replies
        except Exception as exc:
            # Antes da primeira etapa so conta IA sem chave ou fora do ar; o resto e acesso negado ou dado invalido
            if turn.steps or isinstance(exc, (ConfigurationError, ExternalServiceError)):
                _record(turn, conversation_id or "", channel, turn.last_agent, "error", type(exc).__name__)
            raise
        for reply in replies:
            if outcome := _outcome(reply):
                _record(turn, reply.session_id, channel, reply.assigned_agent, outcome)


def _record(
    turn: Turn, conversation_id: str, channel: str, agent: str, outcome: str, error_type: str | None = None
) -> None:
    _pending.append(
        {
            "created_at": datetime.now(timezone.utc), "conversation_hash": conversation_code(conversation_id),
            "channel": channel[:40], "agent": agent[:48], "outcome": outcome, "check_result": turn.check,
            "error_type": error_type, "total_ms": turn.total_ms, "steps_json": turn.steps,
        }
    )


def flush_turns(db: Session) -> int:
    with _flush_lock:
        rows = []
        while _pending:
            rows.append(_pending.popleft())
        if not rows:
            return 0
        try:
            db.add_all(AITurnTrace(**row) for row in rows)
            db.commit()
        except Exception:
            db.rollback()
            _pending.extendleft(reversed(rows))
            raise
        return len(rows)


def get_settings(db: Session) -> dict[str, Any]:
    return get_panel_setting(db, SETTING_KEY, DEFAULTS)


def _slowest(times: list[int]) -> int:
    """De cada 20 respostas, 19 sairam em ate este tempo. A media esconde quem esperou muito."""
    return sorted(times)[math.ceil(len(times) * 0.95) - 1] if times else 0


def overview(db: Session, *, days: int, only_problems: bool = False) -> dict[str, Any]:
    flush_turns(db)
    since = AITurnTrace.created_at >= datetime.now(timezone.utc) - timedelta(days=days)
    rows = db.execute(
        select(
            AITurnTrace.outcome, AITurnTrace.check_result, AITurnTrace.total_ms, AITurnTrace.conversation_hash,
            AITurnTrace.agent,
        ).where(since)
    ).all()
    outcomes, checks = Counter(row.outcome for row in rows), Counter(row.check_result for row in rows)
    times = [row.total_ms for row in rows if row.outcome in ("answered", "human")]
    recent = select(AITurnTrace).where(since)
    if only_problems:
        recent = recent.where(or_(AITurnTrace.outcome == "error", AITurnTrace.check_result.in_(_NEEDS_LOOK)))
    return {
        "days": days,
        "messages": len(rows),
        "conversations": len({row.conversation_hash for row in rows}),
        "to_human": len({row.conversation_hash for row in rows if row.outcome == "human" or row.agent == "human_handoff"}),
        "errors": outcomes["error"],
        "attacks": outcomes["refused"],
        "checks": {name: checks[name] for name in CHECKS},
        "typical_ms": int(median(times)) if times else 0,
        "slowest_ms": _slowest(times),
        "recent": [
            {
                "id": item.id, "created_at": as_utc(item.created_at).isoformat(), "conversation": item.conversation_hash[:6],
                "channel": item.channel, "agent": item.agent, "outcome": item.outcome, "check": item.check_result,
                "error_type": item.error_type, "total_ms": item.total_ms, "steps": item.steps_json,
            }
            for item in db.scalars(recent.order_by(AITurnTrace.id.desc()).limit(_RECENT))
        ],
        "settings": get_settings(db),
    }


@dataclass(frozen=True)
class Problem:
    kind: str
    subject: str
    body: str


def find_problems(db: Session) -> list[Problem]:
    """O que esta ruim nos ultimos 15 minutos. Poucos casos nao bastam: uma falha isolada nao e alerta."""
    config = get_settings(db)
    if not config["alerts"]:
        return []
    since, found = datetime.now(timezone.utc) - _WINDOW, []
    where = "Veja o passo a passo no painel, em IA > Acompanhamento."

    calls: dict[str, list[bool]] = {}
    for model, error in db.execute(
        select(AIUsageEvent.model, AIUsageEvent.error_type).where(
            AIUsageEvent.created_at >= since, AIUsageEvent.agent.not_in(_NOT_SERVICE)
        )
    ):
        calls.setdefault(provider_of(model), []).append(error is not None)
    for provider, failed in calls.items():
        if len(failed) >= 3 and all(failed):
            found.append(Problem(
                f"provider:{provider}", f"A IA da empresa {provider} parou de responder",
                f"As últimas {len(failed)} chamadas falharam. Se é ela que responde aos clientes, quem escreve pelo "
                f"WhatsApp está indo para um atendente e quem escreve pelo site vê um aviso de erro.\n\nConfira a chave e o saldo na empresa, ou troque o modelo em "
                f"IA > Funções da IA. {where}",
            ))

    turns = db.execute(
        select(AITurnTrace.outcome, AITurnTrace.total_ms).where(
            AITurnTrace.created_at >= since, AITurnTrace.outcome != "refused"
        )
    ).all()
    errors = sum(row.outcome == "error" for row in turns)
    # Com a empresa fora do ar, os erros tem a mesma causa: um aviso basta
    if not found and errors >= 3 and errors / len(turns) >= 0.3:
        found.append(Problem(
            "errors", "Muitas mensagens sem resposta da IA",
            f"Nos últimos 15 minutos, {errors} de {len(turns)} mensagens falharam. {where}",
        ))
    times = [row.total_ms for row in turns if row.outcome != "error"]
    if len(times) >= 5 and median(times) > config["slow_seconds"] * 1000:
        found.append(Problem(
            "slow", "A IA está demorando para responder",
            f"Nos últimos 15 minutos, metade das respostas levou mais de {median(times) / 1000:.0f} segundos. "
            f"O seu limite é {config['slow_seconds']}. {where}",
        ))
    return found


def delete_old(db: Session) -> int:
    """Apaga registros antigos. Pedidos e auditoria nunca; conversas so se a loja escolher um prazo."""
    now, removed, config = datetime.now(timezone.utc), 0, get_settings(db)
    for model, days, *only in (
        (AITurnTrace, int(config["keep_days"])),
        (AIUsageEvent, _KEEP_USAGE_DAYS),
        (WebSearchLog, _KEEP_USAGE_DAYS),
        (WebhookProcessedEvent, _KEEP_EVENTS_DAYS),
        (NotificationDispatchLog, _KEEP_NOTICES_DAYS, NotificationDispatchLog.status != "pending_retry"),
    ):
        removed += db.execute(delete(model).where(model.created_at < now - timedelta(days=days), *only)).rowcount
    # Carrinho de quem nunca entrou na conta. Os itens saem junto, pela regra do banco
    removed += db.execute(
        delete(Cart).where(
            Cart.user_id.is_(None),
            Cart.status.in_(("active", "abandoned")),
            Cart.updated_at < now - timedelta(days=_KEEP_VISITOR_CARTS_DAYS),
            ~select(CartItem.id)
            .where(CartItem.cart_id == Cart.id, CartItem.updated_at >= now - timedelta(days=_KEEP_VISITOR_CARTS_DAYS))
            .exists(),
        )
    ).rowcount
    if keep := int(config["keep_conversations_days"]):
        limit = now - timedelta(days=keep)
        removed += db.execute(
            delete(Conversation).where(
                Conversation.updated_at < limit,
                ~select(Message.id).where(Message.conversation_id == Conversation.id, Message.created_at >= limit).exists(),
                ~select(HumanHandoff.id)
                .where(HumanHandoff.conversation_id == Conversation.id, HumanHandoff.status != "resolved")
                .exists(),
            )
        ).rowcount
    db.commit()
    return removed
