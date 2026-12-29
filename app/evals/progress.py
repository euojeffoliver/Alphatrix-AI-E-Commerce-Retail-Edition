"""Andamento de uma avaliacao pedida no painel.

Ela roda em outro processo, porque isola a rede e as configuracoes. Os dois lados conversam por arquivos na
pasta de dados, que todos os processos do servidor enxergam.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

STATE, STOP, USAGE = "andamento.json", "parar", "gasto.jsonl"
# No plano gratuito uma conversa pode esperar alguns minutos pelo limite
SILENT_FOR = timedelta(minutes=15)


def now() -> datetime:
    return datetime.now(timezone.utc)


def write_state(folder: Path, state: dict[str, Any]) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    draft = folder / f"{STATE}.{uuid4().hex}"
    draft.write_text(json.dumps({**state, "updated_at": now().isoformat()}, ensure_ascii=False), encoding="utf-8")
    os.replace(draft, folder / STATE)


def _alive(pid: int | None) -> bool:
    if pid is None:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_state(folder: Path) -> dict[str, Any] | None:
    try:
        state: dict[str, Any] = json.loads((folder / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if state["status"] == "running":
        silent = now() - datetime.fromisoformat(state["updated_at"])
        if silent > SILENT_FOR or not _alive(state.get("pid")):
            state |= {"status": "failed", "message": "A avaliação foi interrompida antes do fim."}
    return state


class Progress:
    """Lado de quem avalia: conta o que ja foi feito e obedece ao botao de parar."""

    def __init__(self, folder: Path, total: int) -> None:
        self.folder = folder
        before = read_state(folder) or {}
        self.state: dict[str, Any] = {
            **before, "status": "running", "pid": os.getpid(), "done": 0, "total": total, "model": None,
        }
        write_state(folder, self.state)

    def stopped(self) -> bool:
        return (self.folder / STOP).exists()

    def model(self, name: str) -> None:
        self.state["model"] = name
        write_state(self.folder, self.state)

    def plan(self, more: int) -> None:
        """Mais conversas pela frente. O total da melhoria so se descobre no caminho."""
        self.state["total"] = max(self.state["total"], self.state["done"] + more)

    def spend(self, events: list[dict[str, Any]]) -> None:
        if events:
            with (self.folder / USAGE).open("a", encoding="utf-8") as file:
                file.writelines(json.dumps(event, default=str) + "\n" for event in events)

    def step(self) -> None:
        self.state["done"] += 1
        write_state(self.folder, self.state)

    def case_done(self, events: list[dict[str, Any]]) -> None:
        self.spend(events)
        self.step()

    def fail(self, message: str) -> None:
        self.state |= {"status": "failed", "message": message}
        write_state(self.folder, self.state)

    def finish(self, report: str) -> None:
        self.state |= {"status": "stopped" if self.stopped() else "done", "report": report}
        write_state(self.folder, self.state)
