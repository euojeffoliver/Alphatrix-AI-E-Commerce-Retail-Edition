"""Medidor de uso da IA: agente, modelo, tokens, tempo e custo. Nunca guarda o texto da conversa.

As chamadas entram em uma fila na memoria e vao ao banco em lote. Gravar na hora abriria outra
conexao no meio da transacao do atendimento, que no SQLite travaria a resposta ao cliente.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import logging
import threading
import time as clock
from typing import Any

import httpx
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.turn_trace import add_step
from app.database.models import AIUsageEvent
from app.services.owner_alerts import notify_owner
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.timezone_utils import now_brasilia

logger = logging.getLogger(__name__)

SETTING_KEY = "ai_usage"
# Dolar por 1 milhao de tokens, das tabelas oficiais em 23/12/2026. A loja pode corrigir no painel.
DEFAULT_PRICES: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    "gemini-embedding-001": {"input": 0.15, "output": 0.0},
    "text-embedding-3-small": {"input": 0.02, "output": 0.0},
    "text-embedding-3-large": {"input": 0.13, "output": 0.0},
    # US$ 0,039 por imagem de 1.290 tokens
    "gemini-2.5-flash-image": {"input": 0.30, "output": 30.0},
    "gemini-3.1-flash-image": {"input": 0.50, "output": 60.0},
    "gemini-3.1-flash-lite-image": {"input": 0.25, "output": 30.0},
    "gemini-nano-banana-3": {"input": 1.50, "output": 30.0},
    "gemini-nano-banana-2.1": {"input": 1.50, "output": 30.0},
    "gemini-3-pro-image": {"input": 2.0, "output": 120.0},
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50},
    # Preco que passa a valer em 01/01/2027; ate la custa metade
    "gemini-3.8-flash": {"input": 1.50, "output": 7.50},
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-4-neon": {"input": 3.0, "output": 15.0},
    "gpt-6-luna": {"input": 0.10, "output": 0.50},
    "gpt-6.1-terra": {"input": 1.0, "output": 5.0},
    "gpt-6.2-sol": {"input": 2.0, "output": 10.0},
    "gpt-6.3-astra": {"input": 8.0, "output": 40.0},
    # Entrada de imagem; a de texto e mais barata (US$ 5)
    "gpt-image-2.6-flare": {"input": 8.0, "output": 30.0},
    "gpt-image-2.6-sunburst": {"input": 8.0, "output": 30.0},
    # Plano pago do Groq; no gratuito o custo real e zero
    "openai/gpt-oss-120b": {"input": 0.33, "output": 0.71},
    "openai/gpt-oss-20b": {"input": 0.17, "output": 0.36},
    "qwen/qwen3.8-27b": {"input": 0.80, "output": 4.00},
    # docs.mistral.ai/inference/pricing
    "mistral-5-nano": {"input": 0.105, "output": 0.30},
    "mistral-5-flash": {"input": 0.21, "output": 0.60},
    "mistral-small-2603": {"input": 0.15, "output": 0.60},
    "mistral-large-4": {"input": 0.70, "output": 2.10},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "claude-sonnet-5-6": {"input": 2.0, "output": 10.0},
    "claude-opus-5-6": {"input": 4.0, "output": 20.0},
    "claude-fable-5-2": {"input": 8.0, "output": 40.0},
}
DEFAULTS: dict[str, Any] = {
    "prices": DEFAULT_PRICES,
    "usd_brl": 5.50,
    "monthly_limit_brl": 0.0,
    "alerted": "",
}
_MAX_PENDING = 5000

_agent: ContextVar[str] = ContextVar("ai_usage_agent", default="outros")
_conversation: ContextVar[str | None] = ContextVar("ai_usage_conversation", default=None)
_pending: deque[dict[str, Any]] = deque(maxlen=_MAX_PENDING)
_flush_lock = threading.Lock()


def conversation_code(conversation_id: str) -> str:
    """Codigo irreversivel: junta as mensagens da mesma conversa sem dizer de quem e."""
    return hashlib.sha256(conversation_id.encode("utf-8")).hexdigest()[:24]


@contextmanager
def usage_scope(*, agent: str | None = None, conversation_id: str | None = None) -> Iterator[None]:
    """Diz de quem sao as chamadas feitas aqui dentro. A conversa vira um codigo irreversivel."""
    tokens: list[tuple[ContextVar[Any], Any]] = []
    if agent is not None:
        tokens.append((_agent, _agent.set(agent)))
    if conversation_id is not None:
        tokens.append((_conversation, _conversation.set(conversation_code(conversation_id))))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def _tokens(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def record_usage(
    *,
    model: str,
    input_tokens: Any = 0,
    output_tokens: Any = 0,
    started: float,
    error: BaseException | None = None,
    agent: str | None = None,
) -> None:
    """Enfileira uma chamada. `started` vem de time.perf_counter()."""
    latency_ms = int((clock.perf_counter() - started) * 1000)
    add_step("model", model.removeprefix("models/"), ms=latency_ms, error=type(error).__name__ if error else None)
    _pending.append(
        {
            "created_at": datetime.now(timezone.utc),
            "agent": (agent or _agent.get())[:48],
            "model": model.removeprefix("models/")[:120],
            "input_tokens": _tokens(input_tokens),
            "output_tokens": _tokens(output_tokens),
            "latency_ms": latency_ms,
            "error_type": type(error).__name__[:80] if error is not None else None,
            "conversation_hash": _conversation.get(),
        }
    )


def queue_events(events: list[dict[str, Any]], *, agent: str) -> None:
    """Poe na fila chamadas medidas por outro processo, como a avaliacao dos modelos."""
    for event in events:
        created_at = datetime.fromisoformat(event["created_at"])
        _pending.append({**event, "created_at": created_at, "agent": agent, "conversation_hash": None})


# Falhas passageiras do Google: o SDK nao tenta de novo sozinho
_TRANSIENT_CODES = {500, 502, 503}
_RETRY_WAITS_SECONDS = (1.0, 3.0)


def _generate_with_retry(client: Any, *, retry: bool, **request: Any) -> Any:
    for wait in _RETRY_WAITS_SECONDS if retry else ():
        try:
            return client.models.generate_content(**request)
        except Exception as exc:
            if getattr(exc, "code", None) not in _TRANSIENT_CODES:
                raise
            logger.warning("Google fora do ar (%s); nova tentativa em %.0f s", getattr(exc, "code", None), wait)
            clock.sleep(wait)
    return client.models.generate_content(**request)


def metered_generate(
    client: Any, *, agent: str, model: str, contents: Any, config: Any = None, retry: bool = True
) -> Any:
    """`client.models.generate_content` do SDK do Google, medido e com nova tentativa se ele cair."""
    started = clock.perf_counter()
    kwargs = {"config": config} if config is not None else {}
    try:
        response = _generate_with_retry(client, retry=retry, model=model, contents=contents, **kwargs)
    except Exception as exc:
        record_usage(model=model, started=started, error=exc, agent=agent)
        raise
    usage = getattr(response, "usage_metadata", None)
    record_usage(
        model=model,
        input_tokens=getattr(usage, "prompt_token_count", 0),
        # O raciocinio do modelo tambem e cobrado como saida
        output_tokens=_tokens(getattr(usage, "candidates_token_count", 0))
        + _tokens(getattr(usage, "thoughts_token_count", 0)),
        started=started,
        agent=agent,
    )
    return response


def get_usage_settings(db: Session) -> dict[str, Any]:
    config = get_panel_setting(db, SETTING_KEY, DEFAULTS)
    # O que a loja corrigiu vale mais; modelo novo entra com o preco de fabrica
    return {**config, "prices": {**DEFAULT_PRICES, **config["prices"]}}


def estimate_cost_brl(
    model: str, input_tokens: int, output_tokens: int, config: dict[str, Any]
) -> float | None:
    cost = _cost_brl(
        {"model": model, "input_tokens": input_tokens, "output_tokens": output_tokens}, config
    )
    return None if cost is None else float(cost)


def price_of(model: str, prices: dict[str, Any]) -> dict[str, float] | None:
    """Preco por 1 milhao de tokens. Os gratuitos do OpenRouter terminam em :free."""
    return {"input": 0.0, "output": 0.0} if model.endswith(":free") else prices.get(model)


def provider_of(model: str) -> str:
    if model.endswith(":free"):
        return "OpenRouter"
    if model.startswith(("mistral-", "ministral-")):
        return "Mistral"
    if "/" in model:
        return "Groq"
    if model.startswith("claude"):
        return "Anthropic"
    if model.startswith(("gpt", "o1", "o3", "o4", "chatgpt")):
        return "OpenAI"
    return "Google"


def _cost_brl(event: dict[str, Any], config: dict[str, Any]) -> Decimal | None:
    price = price_of(event["model"], config["prices"])
    if price is None:
        return None
    usd = (
        Decimal(str(price["input"])) * event["input_tokens"]
        + Decimal(str(price["output"])) * event["output_tokens"]
    ) / 1_000_000
    return (usd * Decimal(str(config["usd_brl"]))).quantize(Decimal("0.000001"))


def flush_usage(db: Session) -> int:
    """Grava o que esta na fila. Devolve quantas chamadas foram gravadas."""
    with _flush_lock:
        events = []
        while _pending:
            events.append(_pending.popleft())
        if not events:
            return 0
        try:
            config = get_usage_settings(db)
            db.add_all(
                AIUsageEvent(**event, estimated_cost_brl=_cost_brl(event, config)) for event in events
            )
            db.commit()
        except Exception:
            db.rollback()
            _pending.extendleft(reversed(events))
            raise
        return len(events)


def _day_start_utc(days_ago: int = 0) -> datetime:
    now = now_brasilia()
    day = now.date() - timedelta(days=days_ago)
    return datetime.combine(day, time.min, tzinfo=now.tzinfo).astimezone(timezone.utc)


def _month_start_utc() -> datetime:
    now = now_brasilia()
    first = datetime.combine(now.date().replace(day=1), time.min, tzinfo=now.tzinfo)
    return first.astimezone(timezone.utc)


def _spent_since(db: Session, since: datetime) -> float:
    total = db.scalar(
        select(func.sum(AIUsageEvent.estimated_cost_brl)).where(AIUsageEvent.created_at >= since)
    )
    return round(float(total or 0), 4)


def warn_if_near_limit(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> bool:
    """Avisa o dono em 80% e em 100% do limite do mes, uma vez cada. So avisa, nao desliga a IA."""
    config = get_usage_settings(db)
    limit = float(config["monthly_limit_brl"] or 0)
    if limit <= 0:
        return False
    spent = _spent_since(db, _month_start_utc())
    level = 100 if spent >= limit else 80 if spent >= limit * 0.8 else 0
    month = now_brasilia().strftime("%Y-%m")
    alerted_month, _, alerted_level = str(config["alerted"]).partition(":")
    if level == 0 or (alerted_month == month and int(alerted_level or 0) >= level):
        return False
    set_panel_setting(db, SETTING_KEY, {"alerted": f"{month}:{level}"})
    db.commit()
    notify_owner(
        db,
        settings,
        subject=f"A IA chegou a {level}% do limite do mês",
        body=(
            f"Gasto estimado no mês: R$ {spent:.2f}\nLimite definido por você: R$ {limit:.2f}\n\n"
            "A IA continua funcionando. O valor é uma estimativa; a cobrança oficial é a do provedor."
        ),
        wuzapi_transport=wuzapi_transport,
    )
    return True


def _daily_usage(db: Session, days: int = 14) -> list[dict[str, Any]]:
    """Gasto e chamadas por dia de Brasilia, do mais antigo para hoje. Dia sem uso entra zerado."""
    today = now_brasilia().date()
    daily = []
    for days_ago in range(days - 1, -1, -1):
        calls, cost = db.execute(
            select(func.count(AIUsageEvent.id), func.sum(AIUsageEvent.estimated_cost_brl)).where(
                AIUsageEvent.created_at >= _day_start_utc(days_ago),
                AIUsageEvent.created_at < _day_start_utc(days_ago - 1),
            )
        ).one()
        daily.append(
            {
                "date": (today - timedelta(days=days_ago)).isoformat(),
                "calls": calls,
                "cost_brl": round(float(cost or 0), 4),
            }
        )
    return daily


def usage_dashboard(db: Session) -> dict[str, Any]:
    """Resumo do dia e do mes para o painel."""
    flush_usage(db)
    month_start = _month_start_utc()
    in_month = AIUsageEvent.created_at >= month_start
    calls, errors, latency, unpriced = db.execute(
        select(
            func.count(AIUsageEvent.id),
            func.count(AIUsageEvent.error_type),
            func.avg(case((AIUsageEvent.error_type.is_(None), AIUsageEvent.latency_ms))),
            func.sum(
                case(
                    (
                        AIUsageEvent.estimated_cost_brl.is_(None)
                        & (AIUsageEvent.input_tokens + AIUsageEvent.output_tokens > 0),
                        1,
                    ),
                    else_=0,
                )
            ),
        ).where(in_month)
    ).one()
    conversations, conversation_cost = db.execute(
        select(
            func.count(func.distinct(AIUsageEvent.conversation_hash)),
            func.sum(AIUsageEvent.estimated_cost_brl),
        ).where(in_month, AIUsageEvent.conversation_hash.is_not(None))
    ).one()

    def group(column: Any) -> list[dict[str, Any]]:
        rows = db.execute(
            select(
                column,
                func.count(AIUsageEvent.id),
                func.sum(AIUsageEvent.input_tokens),
                func.sum(AIUsageEvent.output_tokens),
                func.avg(AIUsageEvent.latency_ms),
                func.sum(AIUsageEvent.estimated_cost_brl),
            )
            .where(in_month)
            .group_by(column)
            .order_by(func.count(AIUsageEvent.id).desc())
        ).all()
        return [
            {
                "name": name,
                "calls": count,
                "input_tokens": int(tokens_in or 0),
                "output_tokens": int(tokens_out or 0),
                "latency_ms": int(avg or 0),
                "cost_brl": round(float(cost), 4) if cost is not None else None,
            }
            for name, count, tokens_in, tokens_out, avg, cost in rows
        ]

    def by_provider(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
        totals: dict[str, dict[str, Any]] = {}
        for row in models:
            name = provider_of(row["name"])
            total = totals.setdefault(
                name,
                {"name": name, "calls": 0, "input_tokens": 0, "output_tokens": 0, "waited": 0, "cost_brl": None},
            )
            for field in ("calls", "input_tokens", "output_tokens"):
                total[field] += row[field]
            total["waited"] += row["latency_ms"] * row["calls"]
            if row["cost_brl"] is not None:
                total["cost_brl"] = round((total["cost_brl"] or 0) + row["cost_brl"], 4)
        for total in totals.values():
            total["latency_ms"] = total.pop("waited") // total["calls"]
        return list(totals.values())

    config = get_usage_settings(db)
    models = group(AIUsageEvent.model)
    return {
        "today_brl": _spent_since(db, _day_start_utc()),
        "month_brl": _spent_since(db, month_start),
        "calls": calls,
        "errors": errors,
        "average_latency_ms": int(latency or 0),
        "conversations": conversations,
        "average_conversation_brl": (
            round(float(conversation_cost or 0) / conversations, 4) if conversations else 0.0
        ),
        "calls_without_price": int(unpriced or 0),
        "daily": _daily_usage(db),
        "by_agent": group(AIUsageEvent.agent),
        "by_provider": by_provider(models),
        "by_model": models,
        "settings": {k: config[k] for k in ("prices", "usd_brl", "monthly_limit_brl")},
    }
