"""Roda as mesmas perguntas em cada modelo e compara acerto, tempo e custo.

    python -m app.evals.run --regras                              # sem IA, sem custo
    python -m app.evals.run -m groq:openai/gpt-oss-120b           # mostra o plano e o custo previsto
    python -m app.evals.run -m groq:openai/gpt-oss-120b --sim     # roda de verdade

As chaves sao as mesmas do painel (Configuracoes > IA) ou do .env. Elas nunca aparecem no relatorio.
"""

from __future__ import annotations

import argparse
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import sys
import time
from typing import Any

from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.agents.chat_channels import ChannelEnvelope
from app.agents.chat_service import ChatService
from app.config import BASE_DIR, Settings, get_settings
from app.database.models import Product
from app.database.session import _normalize_sqlite_url
from app.evals.grading import found_passage, grade, judge
from app.evals.progress import Progress
from app.evals.store import EvalStore, only_ai_hosts
from app.logging_config import redact_sensitive_text
from app.services import ai_usage_service as usage
from app.services.agent_instructions import FILES
from app.services.ai_models_service import CHAT_MODELS, apply_stored, clean_choice
from app.services.llm_factory import KEY_FIELDS, get_chat_model, provider_key

CASES_FILE = Path(__file__).with_name("cases.json")
# Prova escondida: quem melhora as instrucoes nunca ve estas perguntas, para nao decorar as respostas
HIDDEN_FILE = Path(__file__).with_name("hidden_cases.json")
RESULTS_DIR = BASE_DIR / "data" / "evals"
RULES = "regras (sem IA)"
# Media medida no sistema: cerca de 3 chamadas por mensagem do cliente
CALLS_PER_TURN, INPUT_PER_TURN, OUTPUT_PER_TURN = 3, 7_000, 300
_NO_TOKEN_LIMIT = 10**9
# Limites do plano gratuito, por minuto: (chamadas, tokens). Sem limite conhecido, nao espera
FREE_LIMITS: dict[str, tuple[int, int]] = {"groq": (10, 8_000), "openrouter": (20, _NO_TOKEN_LIMIT)}
FREE_DAY: dict[str, tuple[int, int]] = {"groq": (100, 200_000), "openrouter": (50, _NO_TOKEN_LIMIT)}
# Quem ja comprou 10 creditos no OpenRouter usa os gratuitos ate 1.000 vezes por dia, no mesmo ritmo por minuto
_OPENROUTER_DAY_WITH_CREDITS = (1_000, _NO_TOKEN_LIMIT)
SECONDS_PER_TURN = 8
MAX_ERRORS_IN_A_ROW = 3
QUICK_CASES = 10

FACTORY_PRICES: dict[str, Any] = {"prices": usage.DEFAULT_PRICES, "usd_brl": usage.DEFAULTS["usd_brl"]}

AGENT_NAMES = {**FILES, "exchange": "trocas", "receiving_schedule": "recebimento", "recruitment": "vagas"}

Choice = tuple[str, str]


def load_cases(category: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    cases = [
        {**case, "hidden": file == HIDDEN_FILE}
        for file in (CASES_FILE, HIDDEN_FILE)
        for case in json.loads(file.read_text(encoding="utf-8"))
    ]
    return [case for case in cases if category in (None, case["category"])][:limit]


def quick_cases() -> list[dict[str, Any]]:
    """Amostra com todos os assuntos: um caso de cada por volta, ate completar."""
    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for case in load_cases():
        by_category[case["category"]].append(case)
    longest = max(len(group) for group in by_category.values())
    mixed = [group[i] for i in range(longest) for group in by_category.values() if i < len(group)]
    return mixed[:QUICK_CASES]


def minute_limit(provider: str, *, paid: bool) -> tuple[int, int] | None:
    return FREE_LIMITS.get(provider) if not paid or provider == "openrouter" else None


def day_limit(provider: str, *, paid: bool) -> tuple[int, int] | None:
    if not paid:
        return FREE_DAY.get(provider)
    return _OPENROUTER_DAY_WITH_CREDITS if provider == "openrouter" else None


def label(choice: Choice | None) -> str:
    return f"{choice[0]}:{choice[1]}" if choice else RULES


def parse_choice(text: str) -> Choice:
    provider, _, model = text.partition(":")
    if provider not in CHAT_MODELS or not model:
        raise argparse.ArgumentTypeError(f"use empresa:modelo, com empresa em {', '.join(CHAT_MODELS)}")
    return clean_choice("chat", provider, model)


def load_keys() -> dict[str, SecretStr]:
    """Chaves do painel e do .env. O banco da loja e so lido."""
    settings = get_settings()
    url = _normalize_sqlite_url(settings.database_url)
    if not url.startswith("sqlite") or Path(url.split("///", 1)[-1]).is_file():
        engine = create_engine(url)
        try:
            with Session(engine) as db:
                apply_stored(db, settings)
        finally:
            engine.dispose()
    found = {provider: provider_key(settings, provider) for provider in KEY_FIELDS}
    return {provider: SecretStr(key) for provider, key in found.items() if key}


def forget_real_store() -> None:
    """Depois de ler as chaves: daqui em diante nenhuma parte do sistema enxerga o .env da loja."""
    Settings.model_config["env_file"] = None
    for name in list(os.environ):
        if name.lower() in Settings.model_fields:
            del os.environ[name]
    os.environ["SECRET_KEY"] = "chave-so-dos-evals-com-mais-de-32-caracteres"
    get_settings.cache_clear()


class Pace:
    """Espera o minuto virar para caber no plano gratuito."""

    def __init__(self, calls: int, tokens: int) -> None:
        self.calls, self.tokens = calls, tokens
        self._recent: deque[tuple[float, int, int]] = deque()

    def wait(self) -> None:
        while self._recent:
            now = time.monotonic()
            while self._recent and now - self._recent[0][0] >= 60:
                self._recent.popleft()
            calls = sum(item[1] for item in self._recent)
            tokens = sum(item[2] for item in self._recent)
            if not self._recent or (
                calls + CALLS_PER_TURN <= self.calls and tokens + INPUT_PER_TURN <= self.tokens
            ):
                return
            time.sleep(max(0.1, 60 - (now - self._recent[0][0])))

    def spent(self, calls: int, tokens: int) -> None:
        self._recent.append((time.monotonic(), calls, tokens))


def _drain() -> list[dict[str, Any]]:
    """Esvazia o medidor de uso: aqui ele conta o gasto do eval, e nao o da loja."""
    events = []
    while usage._pending:
        events.append(usage._pending.popleft())
    return events


def _cost(events: list[dict[str, Any]], config: dict[str, Any]) -> float | None:
    costs = [
        usage.estimate_cost_brl(e["model"], e["input_tokens"], e["output_tokens"], config) for e in events
    ]
    return None if None in costs else round(sum(c for c in costs if c is not None), 6)


def run_case(
    store: EvalStore,
    case: dict[str, Any],
    choice: Choice | None,
    *,
    judge_llm: Any = None,
    pace: Pace | None = None,
    prices: dict[str, Any] = FACTORY_PRICES,
) -> dict[str, Any]:
    _drain()
    events: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        **{key: case[key] for key in ("id", "category", "agent", "hidden")}, "error": None, "judge": None, "found": None,
    }
    replies = []
    try:
        with store.fresh(choice) as (db, settings):
            catalog = [Decimal(price) for price in db.scalars(select(Product.price))]
            service = ChatService(settings=settings, use_configured_llm=choice is not None, ask_name=False)
            session_id = None
            for turn in case["turns"]:
                if pace:
                    pace.wait()
                envelope = ChannelEnvelope(text=turn, session_id=session_id, channel="web")
                try:
                    reply = service.process_message(db, envelope=envelope)
                finally:
                    new = _drain()
                    events += new
                    if pace:
                        pace.spent(len(new), sum(e["input_tokens"] + e["output_tokens"] for e in new))
                session_id = reply.session_id
                replies.append(reply)
        result["checks"] = grade(case, replies, catalog)
        result["found"] = found_passage(case, replies)
        result["passed"] = all(problem is None for problem in result["checks"].values())
    except Exception as exc:
        # Empresa fora do ar ou sem cota nao e resposta errada: entra separado na conta
        result["error"] = redact_sensitive_text(getattr(exc, "message", None) or str(exc))[:300]
        result["checks"], result["passed"] = {}, None
    if judge_llm is not None and result["error"] is None:
        try:
            result["judge"] = judge(judge_llm, case, replies)
        except Exception as exc:
            result["judge"] = {"nota": None, "motivo": f"O juiz falhou: {type(exc).__name__}"}
        _drain()
    return {
        **result,
        "turns": case["turns"],
        "replies": [redact_sensitive_text(reply.response) for reply in replies],
        "agents": [reply.assigned_agent for reply in replies],
        "calls": len(events),
        "input_tokens": sum(e["input_tokens"] for e in events),
        "output_tokens": sum(e["output_tokens"] for e in events),
        "latency_ms": sum(e["latency_ms"] for e in events),
        "cost_brl": _cost(events, prices),
        "events": events,
    }


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    graded = [r for r in results if r["passed"] is not None]

    def score_by(key: str) -> dict[str, list[int]]:
        groups: dict[str, list[bool]] = defaultdict(list)
        for item in graded:
            if item[key] is not None:
                groups[str(item[key])].append(item["passed"])
        return {name: [sum(items), len(items)] for name, items in sorted(groups.items())}

    scores = [r["judge"]["nota"] for r in results if r["judge"] and r["judge"]["nota"]]
    messages = sum(len(r["replies"]) for r in graded)
    costs = [r["cost_brl"] for r in results]
    return {
        "passed": sum(r["passed"] for r in graded),
        "graded": len(graded),
        "errors": sum(r["error"] is not None for r in results),
        "score": round(sum(r["passed"] for r in graded) / len(graded), 3) if graded else None,
        "by_category": score_by("category"),
        "by_agent": score_by("agent"),
        "hidden": score_by("hidden").get("True", [0, 0]),
        "judge_average": round(sum(scores) / len(scores), 2) if scores else None,
        "calls": sum(r["calls"] for r in results),
        "tokens": sum(r["input_tokens"] + r["output_tokens"] for r in results),
        "seconds_per_message": round(sum(r["latency_ms"] for r in graded) / 1000 / messages, 2) if messages else None,
        "cost_brl": None if None in costs else round(sum(costs), 4),
    }


def run_model(
    store: EvalStore,
    cases: list[dict[str, Any]],
    choice: Choice | None,
    *,
    repeat: int = 1,
    judge_llm: Any = None,
    pace: Pace | None = None,
    prices: dict[str, Any] = FACTORY_PRICES,
    progress: Progress | None = None,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    in_a_row = 0
    for case in [case for case in cases for _ in range(repeat)]:
        if progress and progress.stopped():
            break
        item = run_case(store, case, choice, judge_llm=judge_llm, pace=pace, prices=prices)
        events = item.pop("events")
        results.append(item)
        if progress:
            progress.case_done(events)
        mark = "ERRO  " if item["error"] else "passou" if item["passed"] else "FALHOU"
        why = item["error"] or "; ".join(filter(None, item["checks"].values()))
        print(f"  {mark} {case['id']}{f' ({why})' if why else ''}", flush=True)
        in_a_row = in_a_row + 1 if item["error"] else 0
        if in_a_row == MAX_ERRORS_IN_A_ROW:
            print("  Parei este modelo: três erros seguidos do provedor.")
            break
    return {
        "model": label(choice),
        "planned": len(cases) * repeat,
        "summary": summarize(results),
        "results": results,
    }


def _money(value: float | None) -> str:
    return "sem preço" if value is None else f"R$ {value:.4f}".replace(".", ",")


def report(runs: list[dict[str, Any]], *, judge_name: str | None) -> str:
    lines = [
        "# Comparação dos modelos",
        "",
        f"Rodado em {datetime.now().astimezone():%d/%m/%Y %H:%M}. Juiz: {judge_name or 'não usado'}.",
        "",
        "| Modelo | Acertos | Erros do provedor | Nota do juiz | Tempo de IA por mensagem | Chamadas | Tokens | Custo |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    ranked = sorted(runs, key=lambda run: -(run["summary"]["score"] or 0))
    for run in ranked:
        s = run["summary"]
        hits = f"{s['passed']}/{s['graded']} ({s['score']:.0%})" if s["graded"] else "sem resposta"
        if s["graded"] < run["planned"]:
            hits += f", de {run['planned']} previstos"
        lines.append(
            f"| {run['model']} | {hits} | {s['errors']} | {s['judge_average'] or '-'} | "
            f"{s['seconds_per_message']} s | {s['calls']} | {s['tokens']} | {_money(s['cost_brl'])} |"
        )
    categories = sorted({name for run in runs for name in run["summary"]["by_category"]})
    lines += ["", "## Por assunto", "", f"| Modelo | {' | '.join(categories)} |", "| --- |" + " ---: |" * len(categories)]
    for run in ranked:
        found = run["summary"]["by_category"]
        cells = [f"{found[name][0]}/{found[name][1]}" if name in found else "-" for name in categories]
        lines.append(f"| {run['model']} | {' | '.join(cells)} |")
    lines += ["", "## Por agente", "", f"| Modelo | {' | '.join(AGENT_NAMES.values())} | prova escondida |"]
    lines += ["| --- |" + " ---: |" * (len(AGENT_NAMES) + 1)]
    for run in ranked:
        groups = [run["summary"]["by_agent"].get(agent) for agent in AGENT_NAMES] + [run["summary"]["hidden"]]
        cells = [f"{group[0]}/{group[1]}" if group and group[1] else "-" for group in groups]
        lines.append(f"| {run['model']} | {' | '.join(cells)} |")
    lines += ["", "## O que falhou", ""]
    for run in ranked:
        for item in run["results"]:
            if item["passed"]:
                continue
            why = item["error"] or "; ".join(filter(None, item["checks"].values()))
            lines += [f"- **{run['model']}**, `{item['id']}`: {why}"]
            if item["replies"]:
                lines += [f"  - Cliente: {item['turns'][-1]}", f"  - IA: {' '.join(item['replies'][-1].split())}"]
    return "\n".join(lines) + "\n"


def save(
    runs: list[dict[str, Any]], folder: Path, *, judge_name: str | None, skills: list[dict[str, str]] | None = None
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{datetime.now():%Y%m%d-%H%M%S}.md"
    target.write_text(report(runs, judge_name=judge_name), encoding="utf-8")
    target.with_suffix(".json").write_text(
        json.dumps(
            {
                "created_at": datetime.now().astimezone().isoformat(),
                "judge": judge_name,
                "skills": [skill["name"] for skill in skills or []],
                "runs": runs,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return target


def forecast(choice: Choice, turns: int, prices: dict[str, Any], *, paid: bool) -> dict[str, Any]:
    """Chamadas, custo e espera previstos, pela media medida no sistema."""
    limits = minute_limit(choice[0], paid=paid)
    calls, tokens = turns * CALLS_PER_TURN, turns * (INPUT_PER_TURN + OUTPUT_PER_TURN)
    minutes = max(calls / limits[0], tokens / limits[1]) if limits else turns * SECONDS_PER_TURN / 60
    day = day_limit(choice[0], paid=paid)
    return {
        "model": label(choice),
        "calls": calls,
        "tokens": tokens,
        "minutes": max(1, round(minutes)),
        "cost_brl": usage.estimate_cost_brl(choice[1], INPUT_PER_TURN * turns, OUTPUT_PER_TURN * turns, prices),
        "over_free_day": bool(day and (calls > day[0] or tokens > day[1])),
    }


def _plan(choices: list[Choice], turns: int, judged: int, judge_choice: Choice | None) -> None:
    print("Previsão (valores aproximados):")
    for choice in choices:
        item = forecast(choice, turns, FACTORY_PRICES, paid=True)
        print(f"  {item['model']}: {item['calls']} chamadas, {_money(item['cost_brl'])} no preço pago")
    if judge_choice:
        cost = usage.estimate_cost_brl(judge_choice[1], 600 * judged, 150 * judged, FACTORY_PRICES)
        print(f"  juiz {label(judge_choice)}: {judged * len(choices)} chamadas, {_money((cost or 0) * len(choices))}")


def main(argv: list[str] | None = None) -> int:
    """Roda a prova dos modelos de IA. Pelo terminal, sem --sim, so mostra o custo previsto e nao chama ninguem."""
    parser = argparse.ArgumentParser(prog="python -m app.evals.run", description="Compara modelos de IA no chat da loja.")
    parser.add_argument("-m", "--modelo", type=parse_choice, action="append", default=[], metavar="EMPRESA:MODELO")
    parser.add_argument("--regras", action="store_true", help="inclui o chat sem IA, como referência")
    parser.add_argument("--juiz", type=parse_choice, metavar="EMPRESA:MODELO", help="modelo que dá nota de 1 a 5")
    parser.add_argument("--assunto", help="só um assunto do cases.json")
    parser.add_argument("--limite", type=int, help="só os primeiros N casos")
    parser.add_argument("--repetir", type=int, default=1, help="vezes por caso: a IA varia de uma vez para outra")
    parser.add_argument("--sem-espera", action="store_true", help="plano pago ou com créditos: usa o limite maior")
    parser.add_argument("--minimo", type=float, help="sai com erro se algum modelo acertar menos (0 a 1)")
    parser.add_argument("--saida", type=Path, default=RESULTS_DIR)
    parser.add_argument("--sim", action="store_true", help="confirma o gasto e roda de verdade")
    parser.add_argument("--rapida", action="store_true", help=f"só {QUICK_CASES} casos, com todos os assuntos")
    # Usado pelo painel: chaves, precos e fichas chegam pela entrada padrao, nunca por argumento
    parser.add_argument("--painel", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.repetir < 1 or (args.limite is not None and args.limite < 1):
        parser.error("--repetir e --limite precisam ser 1 ou mais")
    if args.minimo is not None and not 0 <= args.minimo <= 1:
        parser.error("--minimo vai de 0 a 1")
    cases = quick_cases() if args.rapida else load_cases(args.assunto, args.limite)
    if not cases:
        parser.error("nenhum caso com esse filtro")
    if not args.modelo and not args.regras:
        parser.error("escolha ao menos um --modelo ou --regras")

    given: dict[str, Any] = json.loads(sys.stdin.read()) if args.painel else {}
    prices, skills = given.get("prices", FACTORY_PRICES), given.get("skills", [])
    instructions = given.get("instructions", {})
    choices: list[Choice] = list(dict.fromkeys(args.modelo))
    keys: dict[str, SecretStr] = {}
    wanted: set[str] = set()
    if choices:
        turns = sum(len(case["turns"]) for case in cases) * args.repetir
        _plan(choices, turns, sum("judge" in case for case in cases) * args.repetir, args.juiz)
        if not args.sim:
            print("Nada foi chamado. Para rodar de verdade, repita com --sim.")
            return 0
        keys = {name: SecretStr(key) for name, key in given["keys"].items()} if args.painel else load_keys()
        wanted = {provider for provider, _model in [*choices, *([args.juiz] if args.juiz else [])]}
        if missing := sorted(wanted - keys.keys()):
            print(f"Falta conectar a chave de: {', '.join(missing)} (Configurações > IA).")
            return 2
    forget_real_store()
    logging.disable(logging.CRITICAL)

    progress = None
    if args.painel:
        progress = Progress(args.saida, len(cases) * (args.repetir * len(choices) + args.regras))
    store = EvalStore({provider: key for provider, key in keys.items() if provider in wanted}, skills, instructions,
                      style=given.get("style"))
    runs = []
    openrouter_pace: Pace | None = None
    try:
        with only_ai_hosts():
            judge_llm = None
            if args.juiz and choices:
                judge_llm = get_chat_model(store.settings(Path("juiz.db"), args.juiz), choice=args.juiz)
            for choice in [*([None] if args.regras else []), *choices]:
                print(f"\n{label(choice)}")
                if progress:
                    if progress.stopped():
                        break
                    progress.model(label(choice))
                limits = minute_limit(choice[0], paid=args.sem_espera) if choice else None
                pace = Pace(*limits) if limits else None
                if choice and choice[0] == "openrouter":
                    # O limite e da conta: o segundo modelo continua a contagem do primeiro
                    pace = openrouter_pace = openrouter_pace or pace
                runs.append(
                    run_model(
                        store, cases, choice,
                        repeat=args.repetir if choice else 1,
                        judge_llm=judge_llm if choice else None,
                        pace=pace,
                        prices=prices,
                        progress=progress,
                    )
                )
    finally:
        store.close()
        logging.disable(logging.NOTSET)
    target = save(runs, args.saida, judge_name=label(args.juiz) if args.juiz else None, skills=skills)
    if progress:
        progress.finish(target.stem)
    print(f"\n{target.read_text(encoding='utf-8').split('## O que falhou')[0]}\nRelatório: {target}")

    # Modelo que nao respondeu tudo nao pode passar no corte com os poucos casos que acertou
    bad = [r["model"] for r in runs if r["summary"]["graded"] < r["planned"]]
    if args.minimo is not None:
        bad += [r["model"] for r in runs if (r["summary"]["score"] or 0) < args.minimo]
    if bad:
        print(f"Reprovado ou incompleto: {', '.join(dict.fromkeys(bad))}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
