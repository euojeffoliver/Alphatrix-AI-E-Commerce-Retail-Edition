"""Passo a passo de uma mensagem: agente, modelo, ferramenta e conferente, com tempo e erro de cada etapa.

So nomes e numeros: nem o que o cliente escreveu, nem o que a ferramenta devolveu. Fora de uma conversa
(teste no painel, tarefa de fundo) as funcoes daqui nao fazem nada.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import time
from typing import Any, Final

_MAX_STEPS: Final = 60
# Do mais leve ao mais grave: se a mensagem teve mais de um resultado, fica o mais grave
CHECKS: Final = ("approved", "kept", "fixed", "rewritten", "blocked")


@dataclass
class Turn:
    started: float = field(default_factory=time.perf_counter)
    steps: list[dict[str, Any]] = field(default_factory=list)
    check: str | None = None

    @property
    def last_agent(self) -> str:
        return next((item["name"] for item in reversed(self.steps) if item["kind"] == "agent"), "orchestrator")

    @property
    def total_ms(self) -> int:
        return int((time.perf_counter() - self.started) * 1000)


_turn: ContextVar[Turn | None] = ContextVar("turn_trace", default=None)


def current_turn() -> Turn | None:
    return _turn.get()


@contextmanager
def trace_turn() -> Iterator[Turn]:
    turn = Turn()
    token = _turn.set(turn)
    try:
        yield turn
    finally:
        _turn.reset(token)


def add_step(kind: str, name: str, *, ms: int = 0, error: str | None = None) -> dict[str, Any]:
    """Anota uma etapa. `error` e o tipo do erro, nunca a mensagem, que pode ter dado de cliente."""
    entry: dict[str, Any] = {"kind": kind, "name": name[:80], "ms": ms, "error": error[:80] if error else None}
    turn = _turn.get()
    if turn is not None and len(turn.steps) < _MAX_STEPS:
        turn.steps.append(entry)
    return entry


@contextmanager
def step(kind: str, name: str) -> Iterator[dict[str, Any]]:
    """Mede uma etapa. Ela entra na lista ao comecar, para as de dentro virem depois."""
    entry, started = add_step(kind, name), time.perf_counter()
    try:
        yield entry
    except Exception as exc:
        entry["error"] = type(exc).__name__[:80]
        raise
    finally:
        entry["ms"] = int((time.perf_counter() - started) * 1000)


def note_check(outcome: str) -> None:
    """Resultado do conferente: aprovou, ficou em duvida, corrigiu, refez ou barrou."""
    add_step("check", outcome)
    turn = _turn.get()
    if turn is not None and (turn.check is None or CHECKS.index(outcome) > CHECKS.index(turn.check)):
        turn.check = outcome
