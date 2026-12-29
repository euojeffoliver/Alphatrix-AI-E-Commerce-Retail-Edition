"""Conversa de teste no painel: o administrador escreve como cliente e escolhe qual modelo responde.

O chat e o da loja, com os produtos de verdade, mas em uma copia descartavel e em outro processo. Nada do que
acontece ali chega a loja: reserva, troca e chamado somem com a copia, e so as empresas de IA podem ser chamadas.
Os dois lados conversam por um arquivo de comunicacao na pasta temporaria, que todos os processos do servidor enxergam.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from typing import Any, Final

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.chat_channels import ChannelEnvelope
from app.agents.chat_service import ChatService
from app.config import Settings
from app.database.models import (
    AgentInstruction, AppSetting, Category, Inventory, Product, ProductAttribute, ProductPrice, ProductVariant,
    ServiceSkill, StoreSettings,
)
from app.database.session import DatabaseManager
from app.evals import run
from app.evals.panel import _connected, _launch, _prices, folder_of
from app.evals.store import EvalSettings, only_ai_hosts
from app.exceptions import DomainValidationError, ExternalServiceError, ResourceNotFoundError
from app.logging_config import redact_sensitive_text
from app.rag.rag_service import RagService
from app.services import ai_quality_service, pickup_deadline_service, reply_style
from app.services import ai_usage_service as usage
from app.services.ai_models_service import clean_choice
from app.services.llm_factory import KEY_FIELDS, chat_choice, the_provider

USAGE_AGENT: Final = "teste_ao_vivo"
# Quem conversa com o cliente. "all" troca o modelo de todos de uma vez
AGENTS: Final = (
    "orchestrator", "sales", "product", "inventory", "receiving_schedule", "exchange", "recruitment", "operation_info",
)
_PREFIX: Final = "alphatrix-teste-"
_SESSION = re.compile(r"[A-Za-z0-9_]{6,20}")
_CURRENT: Final = "teste-ao-vivo.txt"
_START_SECONDS, _REPLY_SECONDS, _IDLE_SECONDS = 60, 180, 600
_COPIED: Final = (
    Category, Product, ProductVariant, ProductAttribute, ProductPrice, Inventory, StoreSettings, ServiceSkill,
    AgentInstruction,
)
_COPIED_SETTINGS: Final = (reply_style.SETTING_KEY, pickup_deadline_service.PICKUP_DEADLINE_KEY)
_ENDED: Final = "A conversa de teste terminou. Envie de novo para começar outra."


# Lado do painel


def _folder(session: str) -> Path:
    if not _SESSION.fullmatch(session):
        raise ResourceNotFoundError(_ENDED)
    return Path(tempfile.gettempdir()) / f"{_PREFIX}{session}"


def copy_store(db: Session, database: Path) -> None:
    """Produtos, textos da IA e dados publicos da loja. Cliente, pedido, equipe e chave ficam de fora."""
    manager = DatabaseManager(f"sqlite:///{database}", settings=EvalSettings(
        app_env="testing", secret_key="chave-so-dos-evals-com-mais-de-32-caracteres", data_dir=database.parent / "data",
    ))
    tables = [model.__table__ for model in _COPIED]
    try:
        manager.init_db()
        with manager.engine.connect() as copy:
            copy.exec_driver_sql("PRAGMA foreign_keys=OFF")
            for table in tables:
                outside = [
                    column.name for column in table.columns
                    if any(key.column.table not in tables for key in column.foreign_keys)
                ]
                rows = [{**row, **dict.fromkeys(outside)} for row in db.execute(select(table)).mappings()]
                copy.execute(table.delete())
                if rows:
                    copy.execute(table.insert(), rows)
            settings_table = AppSetting.__table__
            for key in _COPIED_SETTINGS:
                if saved := db.get(AppSetting, key):
                    copy.execute(settings_table.insert(), {"key": key, "value_json": saved.value_json})
            copy.commit()
    finally:
        manager.dispose()


def _call(session: str, request: dict[str, Any], timeout: float) -> dict[str, Any]:
    with socket.socket(socket.AF_UNIX) as line:
        line.settimeout(timeout)
        line.connect(str(_folder(session) / "s"))
        line.sendall(json.dumps(request).encode() + b"\n")
        with line.makefile("rb") as answer:
            return dict(json.loads(answer.readline()))


def end(session: str) -> None:
    folder = _folder(session)
    try:
        _call(session, {"end": True}, 2)
    except (OSError, ValueError):
        pass  # Ja tinha terminado, ou esta no meio de uma resposta e sai sozinho por falta de uso
    else:
        shutil.rmtree(folder, ignore_errors=True)


def start(db: Session, settings: Settings) -> str:
    """Uma conversa por vez na loja: cada uma ocupa memoria do servidor."""
    results = folder_of(settings)
    results.mkdir(parents=True, exist_ok=True)
    current = results / _CURRENT
    if current.is_file():
        try:
            end(current.read_text(encoding="utf-8").strip())
        except ResourceNotFoundError:
            pass
    folder = Path(tempfile.mkdtemp(prefix=_PREFIX))
    session = folder.name.removeprefix(_PREFIX)
    try:
        copy_store(db, folder / "loja.db")
        given = {
            "folder": str(folder),
            "keys": _connected(settings),
            "chat": chat_choice(settings),
            "agents": settings.ai_agent_models,
            "functions": settings.ai_function_models,
            "vector_store": str(settings.resolved_vector_store_dir),
            # O indice dos PDFs so abre com a chave que o selou
            "secret": settings.secret_key.get_secret_value(),
        }
        db.rollback()  # Devolve a conexao do banco: a subida leva alguns segundos
        process = _launch([sys.executable, "-m", "app.evals.live"], json.dumps(given), results / "teste-ao-vivo.log")
        threading.Thread(target=process.wait, daemon=True).start()
        limit = time.monotonic() + _START_SECONDS
        while not (folder / "s").exists():
            if process.poll() is not None or time.monotonic() > limit:
                process.kill()
                raise ExternalServiceError("Não consegui começar a conversa de teste. Tente de novo.")
            time.sleep(0.1)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    current.write_text(session, encoding="utf-8")
    return session


def check_choice(settings: Settings, agent: str, choice: tuple[str, str] | None) -> tuple[str, str] | None:
    if agent != "all" and agent not in AGENTS:
        raise DomainValidationError("Este agente não conversa com clientes.")
    if choice is None:
        return None
    provider, model = clean_choice("chat", *choice)
    if provider not in _connected(settings):
        raise DomainValidationError(f"Conecte a chave d{the_provider(provider)} antes, na aba Chaves.")
    return provider, model


def ask(
    db: Session, settings: Settings, *, session: str | None, message: str, agent: str, choice: tuple[str, str] | None
) -> dict[str, Any]:
    choice = check_choice(settings, agent, choice)
    prices = _prices(db)
    session = session or start(db, settings)
    db.rollback()
    try:
        answer = _call(session, {"message": message, "agent": agent, "choice": choice}, _REPLY_SECONDS)
    except TimeoutError as exc:
        raise ExternalServiceError("O modelo demorou mais de 3 minutos e a resposta foi abandonada.") from exc
    except (OSError, ValueError) as exc:
        raise ResourceNotFoundError(_ENDED) from exc
    events = answer.pop("events")
    usage.queue_events(events, agent=USAGE_AGENT)
    usage.flush_usage(db)
    return {
        **answer,
        "session": session,
        "cost_brl": run._cost(events, prices),
        "models": [
            {"agent": e["agent"], "model": e["model"], "seconds": round(e["latency_ms"] / 1000, 1), "failed": bool(e["error_type"])}
            for e in events
        ],
    }


# Lado da copia, em outro processo


class LiveChat:
    def __init__(self, given: dict[str, Any]) -> None:
        folder = Path(given["folder"])
        self.current = {"chat": tuple(given["chat"]), "agents": given["agents"]}
        common: dict[str, Any] = {
            "app_env": "testing",
            "data_dir": folder / "data",
            "documents_dir": folder / "data" / "documents",
            "uploads_dir": folder / "data" / "uploads",
            "database_url": f"sqlite:///{folder / 'loja.db'}",
            "ai_function_models": given["functions"],
            **{KEY_FIELDS[provider]: SecretStr(key) for provider, key in given["keys"].items()},
        }
        self.settings = EvalSettings(
            secret_key="chave-so-dos-evals-com-mais-de-32-caracteres", vector_store_dir=folder / "data" / "v", **common
        )
        documents = EvalSettings(secret_key=given["secret"], vector_store_dir=Path(given["vector_store"]), **common)
        self.manager = DatabaseManager(self.settings.database_url, settings=self.settings)
        self.service = ChatService(settings=self.settings, rag_service=RagService(settings=documents), ask_name=False)
        self.session_id: str | None = None

    def use(self, agent: str, choice: list[str] | None) -> None:
        """O modelo pode mudar no meio da conversa: vale a partir desta mensagem."""
        general, agents = self.current["chat"], dict(self.current["agents"])
        if choice and agent == "all":
            general, agents = tuple(choice), {}
        elif choice:
            agents[agent] = {"provider": choice[0], "model": choice[1]}
        self.settings.ai_chat_provider, self.settings.ai_chat_model = general
        self.settings.ai_agent_models = agents

    def answer(self, request: dict[str, Any]) -> dict[str, Any]:
        self.use(request["agent"], request["choice"])
        run._drain()
        ai_quality_service._pending.clear()
        started = time.perf_counter()
        result: dict[str, Any] = {"reply": "", "agent": None, "tools": [], "check": None, "error": None}
        try:
            with self.manager.session_factory() as db:
                envelope = ChannelEnvelope(text=request["message"], session_id=self.session_id, channel="web")
                reply = self.service.process_message(db, envelope=envelope)
            self.session_id = reply.session_id
            result |= {"reply": reply.response, "agent": reply.assigned_agent, "handoff": reply.requires_human_handoff}
        except Exception as exc:
            result["error"] = redact_sensitive_text(getattr(exc, "message", None) or type(exc).__name__)[:300]
        turns = list(ai_quality_service._pending)
        if turns:
            result["check"] = turns[-1]["check_result"]
            result["tools"] = [step["name"] for step in turns[-1]["steps_json"] if step["kind"] == "tool"]
        events = [{**event, "created_at": str(event["created_at"])} for event in run._drain()]
        return {**result, "seconds": round(time.perf_counter() - started, 1), "events": events}


def serve(given: dict[str, Any]) -> None:
    """Responde uma mensagem por vez e termina sozinho depois de 10 minutos parado."""
    folder = Path(given["folder"])
    chat = LiveChat(given)
    try:
        with only_ai_hosts(), socket.socket(socket.AF_UNIX) as door:
            # A pasta so abre para o usuario do sistema que roda a loja
            door.bind(str(folder / "s"))
            door.listen(2)
            while True:
                door.settimeout(_IDLE_SECONDS)
                try:
                    line, _address = door.accept()
                except TimeoutError:
                    return
                ending = False
                with line:
                    try:
                        line.settimeout(10)
                        with line.makefile("rb") as sent:
                            request = json.loads(sent.readline())
                        ending = bool(request.get("end"))
                        line.sendall(json.dumps({} if ending else chat.answer(request)).encode() + b"\n")
                    except (OSError, ValueError):
                        pass  # O painel desistiu desta mensagem
                if ending:
                    return
    finally:
        chat.manager.dispose()
        shutil.rmtree(folder, ignore_errors=True)


def main() -> int:
    given: dict[str, Any] = json.loads(sys.stdin.read())
    run.forget_real_store()
    logging.disable(logging.CRITICAL)
    serve(given)
    return 0


if __name__ == "__main__":
    sys.exit(main())
