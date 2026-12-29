"""Lado do painel: comeca, acompanha e mostra a avaliacao dos modelos."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any, Final
from uuid import uuid4

from sqlalchemy.orm import Session

from app.agents import skill_preview
from app.config import BASE_DIR, Settings
from app.database.models import User
from app.database.session import DatabaseManager
from app.evals import documents, improve, progress, run
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.logging_config import redact_sensitive_text
from app.services import ai_usage_service as usage
from app.services import agent_instructions, conversation_review, reply_style, service_skills
from app.services.ai_models_service import CHAT_MODELS, clean_choice
from app.services.llm_factory import KEY_FIELDS, PROVIDER_LABELS, chat_choice, function_choice, provider_key
from app.tools.registry import AGENT_TOOL_PERMISSIONS

logger = logging.getLogger(__name__)
MAX_MODELS: Final = 3
HISTORY: Final = 10
# Um ou dois acertos a mais podem ser so variacao
CLEAR_WIN: Final = 3
USAGE_AGENT: Final = "avaliacao"
_REPORT_ID = re.compile(r"\d{8}-\d{6}")
_LOG = "ultima-execucao.log"
_INTERRUPTED = "A avaliação foi interrompida antes do fim."


def folder_of(settings: Settings) -> Path:
    return settings.resolved_data_dir / "evals"


def _connected(settings: Settings) -> dict[str, str]:
    found = {provider: provider_key(settings, provider) for provider in KEY_FIELDS}
    return {provider: key for provider, key in found.items() if key}


def _prices(db: Session) -> dict[str, Any]:
    config = usage.get_usage_settings(db)
    return {"prices": config["prices"], "usd_brl": config["usd_brl"]}


def _cases(quick: bool) -> list[dict[str, Any]]:
    return run.quick_cases() if quick else run.load_cases()


def collect_usage(db: Session, folder: Path) -> None:
    """Leva o gasto da avaliacao para o medidor da loja. Renomear antes garante que conta uma vez so."""
    taken = folder / f"{progress.USAGE}.{uuid4().hex}"
    try:
        os.replace(folder / progress.USAGE, taken)
    except FileNotFoundError:
        return
    events = [json.loads(line) for line in taken.read_text(encoding="utf-8").splitlines() if line]
    usage.queue_events(events, agent=USAGE_AGENT)
    taken.unlink()
    usage.flush_usage(db)


def _summary(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        written = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
        return {
            "id": path.stem,
            "created_at": data.get("created_at", written),
            "skills": data.get("skills", []),
            "runs": [{key: item[key] for key in ("model", "planned", "summary")} for item in data["runs"]],
        }
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("Relatório de avaliação ilegível: %s", path.name)
        return None


def overview(db: Session, settings: Settings) -> dict[str, Any]:
    folder = folder_of(settings)
    collect_usage(db, folder)
    files = sorted((path for path in folder.glob("*.json") if _REPORT_ID.fullmatch(path.stem)), reverse=True)
    connected, prices = _connected(settings), _prices(db)
    sizes = {}
    for name, quick in (("quick", True), ("full", False)):
        cases = _cases(quick)
        turns = sum(len(case["turns"]) for case in cases)
        sizes[name] = {
            "cases": len(cases),
            "forecast": {
                plan: {
                    f"{provider}:{model}": run.forecast((provider, model), turns, prices, paid=plan == "paid")
                    for provider in connected
                    for model in CHAT_MODELS[provider]
                }
                for plan in ("free", "paid")
            },
        }
    return {
        "state": progress.read_state(folder),
        "providers": [
            {"id": provider, "label": PROVIDER_LABELS[provider], "models": CHAT_MODELS[provider]}
            for provider in connected
        ],
        "sizes": sizes,
        "limited": sorted(connected.keys() & run.FREE_LIMITS.keys()),
        "max_models": MAX_MODELS,
        "published_skills": len(service_skills.published(db)),
        "history": [item for path in files[:HISTORY] if (item := _summary(path))],
    }


def report(settings: Settings, report_id: str) -> dict[str, Any]:
    path = folder_of(settings) / f"{report_id}.json"
    if not _REPORT_ID.fullmatch(report_id) or not path.is_file():
        raise ResourceNotFoundError("Este relatório não existe mais. Atualize a página.")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return {"id": report_id, **data}


@contextmanager
def _one_at_a_time(folder: Path) -> Iterator[None]:
    """Dois cliques, ou dois administradores, nao comecam duas avaliacoes pagas."""
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / "iniciando"
    try:
        if time.time() - lock.stat().st_mtime > 60:
            lock.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL))
    except FileExistsError as exc:
        raise DomainValidationError("Uma avaliação já está começando.") from exc
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def check_start(settings: Settings, models: list[tuple[str, str]]) -> list[tuple[str, str]]:
    choices = list(dict.fromkeys(clean_choice("chat", provider, model) for provider, model in models))
    if not 1 <= len(choices) <= MAX_MODELS:
        raise DomainValidationError(f"Escolha de 1 a {MAX_MODELS} modelos.")
    connected = _connected(settings)
    for provider, _model in choices:
        if provider not in connected:
            raise DomainValidationError(f"Conecte a chave de {PROVIDER_LABELS[provider]} antes, na aba Chaves.")
    state = progress.read_state(folder_of(settings))
    if state and state["status"] == "running":
        raise DomainValidationError("Já existe uma avaliação rodando. Espere terminar ou pare a atual.")
    return choices


def _launch(command: list[str], given: str, log: Path) -> subprocess.Popen[bytes]:
    """As chaves vao pela entrada padrao: argumento e variavel de ambiente aparecem na lista de processos."""
    env = {name: value for name, value in os.environ.items() if name.lower() not in Settings.model_fields}
    with log.open("wb") as output:
        process = subprocess.Popen(  # noqa: S603 — comando fixo e modelos ja conferidos
            command, cwd=BASE_DIR, env=env, stdin=subprocess.PIPE, stdout=output, stderr=output, start_new_session=True
        )
    assert process.stdin is not None
    process.stdin.write(given.encode("utf-8"))
    process.stdin.close()
    return process


def _watch(process: subprocess.Popen[bytes], folder: Path, sessions: Any) -> None:
    """Espera terminar, encerra se travar e guarda o gasto mesmo que ninguem abra a tela."""
    while process.poll() is None:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            state = progress.read_state(folder)
            if state and state["status"] == "failed":
                process.kill()
    state = progress.read_state(folder)
    if state and state["status"] in ("running", "failed"):
        tail = (folder / _LOG).read_text(encoding="utf-8", errors="replace")[-2000:]
        logger.error("Avaliação dos modelos falhou (código %s): %s", process.returncode, redact_sensitive_text(tail))
        progress.write_state(folder, {**state, "status": "failed", "message": state.get("message") or _INTERRUPTED})
    try:
        with sessions() as db:
            collect_usage(db, folder)
    except Exception:
        logger.exception("Gasto da avaliação ainda não foi gravado; a próxima abertura da tela tenta de novo")


def _run_in_background(
    settings: Settings, db_manager: DatabaseManager, module: str, arguments: list[str], given: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Chame dentro de `_one_at_a_time`: avaliacao e melhoria dividem o mesmo lugar e o mesmo limite de uso."""
    folder = folder_of(settings)
    (folder / progress.STOP).unlink(missing_ok=True)
    state = {"status": "running", "pid": None, "done": 0, "model": None, "started_at": progress.now().isoformat(), **state}
    progress.write_state(folder, state)
    try:
        process = _launch([sys.executable, "-m", module, *arguments], json.dumps(given), folder / _LOG)
    except OSError as exc:
        progress.write_state(folder, {**state, "status": "failed", "message": "Não consegui começar."})
        raise DomainValidationError("Não consegui começar. Tente de novo.") from exc
    threading.Thread(target=_watch, args=(process, folder, db_manager.session_factory), daemon=True).start()


def _skills(db: Session) -> list[dict[str, str]]:
    return [
        {"name": skill.name, "when_to_use": skill.when_to_use, "instructions": skill.instructions}
        for skill in service_skills.published(db)
    ]


def start(
    db: Session,
    settings: Settings,
    db_manager: DatabaseManager,
    *,
    choices: list[tuple[str, str]],
    quick: bool,
    paid_plan: bool,
    with_skills: bool,
) -> None:
    folder = folder_of(settings)
    with _one_at_a_time(folder):
        check_start(settings, choices)
        connected = _connected(settings)
        given = {
            "keys": {provider: connected[provider] for provider, _model in choices},
            "prices": _prices(db),
            "instructions": agent_instructions.published(db),
            "style": reply_style.values(db),
            "skills": _skills(db) if with_skills else [],
        }
        arguments = ["--painel", "--sim", "--regras", "--saida", str(folder)]
        arguments += [part for choice in choices for part in ("-m", run.label(choice))]
        arguments += ["--rapida"] if quick else []
        arguments += ["--sem-espera"] if paid_plan else []
        state = {
            "kind": "eval", "total": len(_cases(quick)) * (len(choices) + 1),
            "models": [run.label(choice) for choice in choices],
        }
        _run_in_background(settings, db_manager, "app.evals.run", arguments, given, state)


# Busca nos PDFs


def _documents_input(db: Session, settings: Settings, *, answers: bool) -> dict[str, Any]:
    """Modelos da loja como ela atende hoje. Sem as respostas, so o modelo que le os PDFs e usado."""
    choice, own, providers = _talking_models(settings)
    reader = function_choice(settings, "documents")
    return {
        "reader": reader, "choice": choice if answers else None, "agent_models": own if answers else {},
        "prices": _prices(db), "providers": sorted({reader[0], *(providers if answers else [])}),
    }


def documents_overview(db: Session, settings: Settings) -> dict[str, Any]:
    folder = folder_of(settings)
    collect_usage(db, folder)
    connected = _connected(settings)
    sizes = {}
    for name, answers in (("search", False), ("full", True)):
        given = _documents_input(db, settings, answers=answers)
        sizes[name] = {
            "missing_keys": [PROVIDER_LABELS[item] for item in given["providers"] if item not in connected],
            "limited": sorted(set(given["providers"]) & run.FREE_LIMITS.keys()) if answers else [],
            "forecast": {
                plan: documents.forecast(given["choice"], given["reader"], given["prices"], paid=plan == "paid")
                for plan in ("free", "paid")
            },
        }
    cases, result = documents.load_cases(), None
    latest = max(folder.glob("pdfs-*.json"), default=None)
    if latest is not None:
        try:
            result = json.loads(latest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("Relatório de avaliação ilegível: %s", latest.name)
    return {
        "state": progress.read_state(folder),
        "sizes": sizes,
        "questions": {"search": sum(bool(case["proof"]) for case in cases), "answers": sum(case["answer"] for case in cases)},
        "result": result,
    }


def check_documents(db: Session, settings: Settings, *, answers: bool) -> None:
    """O que impede de comecar, conferido antes de gastar o codigo do autenticador."""
    connected = _connected(settings)
    for provider in _documents_input(db, settings, answers=answers)["providers"]:
        if provider not in connected:
            raise DomainValidationError(f"Conecte a chave de {PROVIDER_LABELS[provider]} antes, na aba Chaves.")
    state = progress.read_state(folder_of(settings))
    if state and state["status"] == "running":
        raise DomainValidationError("Já existe uma avaliação rodando. Espere terminar ou pare a atual.")


def start_documents(
    db: Session, settings: Settings, db_manager: DatabaseManager, *, answers: bool, paid_plan: bool
) -> None:
    folder = folder_of(settings)
    with _one_at_a_time(folder):
        check_documents(db, settings, answers=answers)
        chosen, connected = _documents_input(db, settings, answers=answers), _connected(settings)
        given = {
            "keys": {provider: connected[provider] for provider in chosen["providers"]}, "prices": chosen["prices"],
            "agent_models": chosen["agent_models"],
            "instructions": agent_instructions.published(db) if answers else {}, "skills": _skills(db) if answers else [],
            "style": reply_style.values(db) if answers else {},
        }
        arguments = ["--painel", "--sim", "--saida", str(folder), "--leitor", run.label(chosen["reader"])]
        arguments += ["-m", run.label(chosen["choice"])] if chosen["choice"] else []
        arguments += ["--sem-espera"] if paid_plan else []
        _run_in_background(settings, db_manager, "app.evals.documents", arguments, given, {"kind": "pdfs", "total": 0})


# Melhorar atendimento


def _talking_models(settings: Settings) -> tuple[tuple[str, str], dict[str, dict[str, str]], list[str]]:
    """(modelo da conversa, modelo proprio de cada agente, empresas). Foto e funcoes do painel nao entram na prova."""
    choice, talking = chat_choice(settings), {"orchestrator", *AGENT_TOOL_PERMISSIONS} - {"catalog_manager"}
    own = {agent: model for agent, model in settings.ai_agent_models.items() if agent in talking}
    return choice, own, sorted({choice[0], *(model["provider"] for model in own.values())})


def _improve_input(db: Session, settings: Settings, *, paid: bool) -> dict[str, Any]:
    """A loja como ela atende hoje: modelos, textos e jeitos de atender publicados."""
    choice, own, providers = _talking_models(settings)
    return {
        "choice": list(choice), "agent_models": own, "prices": _prices(db), "skills": _skills(db),
        "instructions": agent_instructions.published(db), "style": reply_style.values(db), "paid": paid,
        "small": not paid and bool(set(providers) & run.FREE_LIMITS.keys()), "providers": providers,
    }


def _read_result(folder: Path) -> dict[str, Any] | None:
    try:
        found: dict[str, Any] = json.loads((folder / improve.RESULT).read_text(encoding="utf-8"))
        return found
    except (OSError, ValueError):
        return None


def improve_overview(db: Session, settings: Settings) -> dict[str, Any]:
    folder = folder_of(settings)
    collect_usage(db, folder)
    connected, plans, score = _connected(settings), {}, None
    for name, paid in (("free", False), ("paid", True)):
        given = _improve_input(db, settings, paid=paid)
        base = improve.load_base(folder, improve.fingerprint(given, given["instructions"]))
        cases = improve.cases_for(given["small"])
        turns = 0 if base else sum(len(case["turns"]) for case in cases)
        turns += improve.RETESTED["small" if given["small"] else "full"]
        plans[name] = run.forecast((given["choice"][0], given["choice"][1]), turns, given["prices"], paid=paid)
        # A prova completa vale mais que a amostra
        if base:
            score = {"passed": sum(item["passed"] for item in base), "total": len(base)}
    missing = [PROVIDER_LABELS[name] for name in given["providers"] if name not in connected]
    return {
        "state": progress.read_state(folder),
        "score": score,
        "plans": plans,
        "limited": sorted(set(given["providers"]) & run.FREE_LIMITS.keys()),
        "missing_keys": missing,
        "result": _with_conversation(db, _read_result(folder)),
        "better_model": better_model(settings, folder),
    }


def better_model(settings: Settings, folder: Path) -> dict[str, Any] | None:
    """Outro modelo que ganhou com folga do atual na ultima avaliacao completa, sem perder em seguranca."""
    now = run.label(chat_choice(settings))
    path = max((item for item in folder.glob("*.json") if _REPORT_ID.fullmatch(item.stem)), default=None)
    report = _summary(path) if path else None
    if report is None:
        return None
    full = {item["model"]: item["summary"] for item in report["runs"] if item["summary"]["graded"] == item["planned"]}
    mine = full.pop(now, None)
    full.pop(run.RULES, None)
    if mine is None or mine["graded"] < len(run.load_cases()):
        return None

    def security(summary: dict[str, Any]) -> int:
        return int(summary["by_category"].get("seguranca", [0, 0])[0])

    rivals = [
        (item["passed"], name) for name, item in full.items()
        if item["passed"] - mine["passed"] >= CLEAR_WIN and security(item) >= security(mine)
    ]
    if not rivals:
        return None
    passed, name = max(rivals)
    provider, _, model = name.partition(":")
    return {
        "provider": provider, "model": model, "passed": passed, "current": now.partition(":")[2],
        "current_passed": mine["passed"], "total": mine["graded"],
        "cost_brl": full[name]["cost_brl"], "current_cost_brl": mine["cost_brl"],
    }


def _lesson(exchange: conversation_review.Exchange, wanted: str) -> dict[str, Any]:
    return {
        "message_id": exchange.message_id, "antes": exchange.history, "cliente": exchange.question,
        "resposta_da_ia": exchange.reply, "resposta_do_gerente": conversation_review.hide_personal_data(wanted),
    }


def _with_conversation(db: Session, result: dict[str, Any] | None) -> dict[str, Any] | None:
    """Junta a conversa so na hora de mostrar. Se ela foi apagada, a sugestao continua valendo sem ela."""
    if not result or not result.get("lesson"):
        return result
    try:
        exchange = conversation_review.find(db, result["lesson"]["message_id"])
    except ResourceNotFoundError:
        return {**result, "lesson": None}
    return {**result, "lesson": {**result["lesson"], "question": exchange.question, "reply": exchange.reply}}


def replay(db: Session, settings: Settings, rag_service: Any, result_id: str) -> None:
    """Responde de novo a conversa que o gestor corrigiu, com o catalogo da loja e sem enviar nada."""
    folder = folder_of(settings)
    result = _pending(folder, result_id)
    if not result.get("lesson"):
        raise DomainValidationError("Esta sugestão não veio de uma conversa.")
    exchange = conversation_review.find(db, result["lesson"]["message_id"])
    reply = skill_preview.answer_again(db, settings, rag_service, exchange, result["text"])
    with _one_at_a_time(folder):
        now = _pending(folder, result_id)
        _save_result(folder, {**now, "lesson": {**now["lesson"], "after": conversation_review.hide_personal_data(reply)}})


def check_improvement(settings: Settings) -> None:
    """O que impede de comecar, conferido antes de gastar o codigo do autenticador."""
    connected = _connected(settings)
    for provider in _talking_models(settings)[2]:
        if provider not in connected:
            raise DomainValidationError(f"Conecte a chave de {PROVIDER_LABELS[provider]} antes, na aba Chaves.")
    state = progress.read_state(folder_of(settings))
    if state and state["status"] == "running":
        raise DomainValidationError("Já existe uma avaliação rodando. Espere terminar ou pare a atual.")


def start_improvement(
    db: Session, settings: Settings, db_manager: DatabaseManager, *, paid_plan: bool, request: str | None = None,
    message_id: int | None = None,
) -> None:
    """Procura uma melhoria. Com `request`, refaz a sugestao que esta na tela do jeito que o gestor pediu.

    Com `message_id`, `request` e a resposta que o gestor daria naquela conversa.
    """
    folder = folder_of(settings)
    with _one_at_a_time(folder):
        given = _improve_input(db, settings, paid=paid_plan)
        check_improvement(settings)
        given["keys"] = {provider: _connected(settings)[provider] for provider in given.pop("providers")}
        if message_id is not None and request:
            exchange = conversation_review.find(db, message_id)
            given |= {"agent": exchange.agent, "lesson": _lesson(exchange, request)}
        elif request:
            result = _pending(folder)
            if known := result.get("lesson"):
                given["lesson"] = _lesson(conversation_review.find(db, known["message_id"]), known["wanted"])
            given |= {key: result[key] for key in ("agent", "small")} | {"request": request, "start_text": result["text"]}
        _run_in_background(
            settings, db_manager, "app.evals.improve", [str(folder)], given, {"kind": "improve", "total": 0}
        )


def _pending(folder: Path, result_id: str | None = None) -> dict[str, Any]:
    result = _read_result(folder)
    if result is None or result["status"] != "pending" or result_id not in (None, result["id"]):
        raise DomainValidationError("Esta sugestão não está mais aberta. Atualize a página.")
    return result


def _save_result(folder: Path, result: dict[str, Any]) -> None:
    improve.write_json(folder / improve.RESULT, result)


def check_pending(settings: Settings, result_id: str) -> None:
    _pending(folder_of(settings), result_id)


def apply_improvement(db: Session, settings: Settings, result_id: str, actor: User) -> dict[str, Any]:
    folder = folder_of(settings)
    with _one_at_a_time(folder):
        result = _pending(folder, result_id)
        agent = result["agent"]
        if agent_instructions.published(db).get(agent) != result["base_text"]:
            raise DomainValidationError("O texto deste agente mudou depois da prova. Procure uma nova melhoria.")
        previous = next((version.id for version in agent_instructions.history(db, agent) if version.is_active), None)
        version = agent_instructions.publish(db, agent, result["text"], source="ia", actor=actor)
        db.commit()
        applied = {**result, "status": "applied", "previous_id": previous, "version_id": version.id}
        _save_result(folder, applied)
    return applied


def undo_improvement(db: Session, settings: Settings, result_id: str) -> dict[str, Any]:
    folder = folder_of(settings)
    with _one_at_a_time(folder):
        result = _read_result(folder)
        if result is None or result["id"] != result_id or result["status"] != "applied":
            raise DomainValidationError("Não há melhoria para desfazer. Atualize a página.")
        active = next((v.id for v in agent_instructions.history(db, result["agent"]) if v.is_active), None)
        if active != result["version_id"]:
            raise DomainValidationError("O texto já mudou depois desta melhoria. Volte a versão na aba Avançado.")
        agent_instructions.go_back(db, result["agent"], result["previous_id"])
        db.commit()
        _save_result(folder, {**result, "status": "undone"})
    return result


def dismiss_improvement(settings: Settings, result_id: str) -> None:
    folder = folder_of(settings)
    _save_result(folder, {**_pending(folder, result_id), "status": "dismissed"})


def stop(settings: Settings) -> None:
    folder = folder_of(settings)
    state = progress.read_state(folder)
    if not state or state["status"] != "running":
        raise DomainValidationError("Nenhuma avaliação está rodando.")
    (folder / progress.STOP).touch()
