"""Avalia a busca nos PDFs (RAG): se ela acha o trecho certo e se a resposta e fiel a ele.

    python -m app.evals.documents --so-palavras                                # sem IA, sem custo
    python -m app.evals.documents                                              # mostra o plano e o custo previsto
    python -m app.evals.documents -m groq:openai/gpt-oss-120b --sim            # busca e respostas de verdade

Os documentos sao ficticios, viram PDF de verdade e passam pelo mesmo envio, corte e indice da loja.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime
import json
import logging
from pathlib import Path
import sys
from typing import Any, Final

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from pydantic import SecretStr

from app.evals import run
from app.evals.grading import plain_text
from app.evals.progress import Progress
from app.evals.store import EvalStore, only_ai_hosts
from app.logging_config import redact_sensitive_text
from app.rag.rag_service import RagService
from app.rag.retriever import document_to_retrieved_source
from app.services import ai_usage_service as usage
from app.services.ai_functions import build_embeddings
from app.services.ai_models_service import clean_choice

CASES_FILE: Final = Path(__file__).with_name("document_cases.json")
FOLDER: Final = Path(__file__).with_name("documents")
PAGE_BREAK: Final = "\n===\n"
DEFAULT_READER: Final = ("google", "gemini-embedding-001")
# O mesmo numero de trechos que o agente recebe em `search_knowledge_base`
TOP: Final = 6
WORDS, MEANING, CURRENT, BALANCED = "palavras", "significado", "atual", "equilibrada"
SEARCHES: Final[dict[str, str]] = {
    CURRENT: "Busca da loja hoje",
    WORDS: "Só palavras iguais",
    MEANING: "Só significado",
    BALANCED: "As duas em partes iguais (teste)",
}
KINDS: Final[dict[str, str]] = {
    "palavras": "Com as palavras do documento",
    "outro_jeito": "Do jeito do cliente",
    "codigo": "Código ou linha de tabela",
    "sem_resposta": "O que a loja não informa",
}
# Constante usual da fusao por posicao (Reciprocal Rank Fusion)
_RRF: Final = 60
_CANDIDATES: Final = 20


# Material


def load_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    return cases


def document_pages() -> dict[str, list[str]]:
    return {f"{path.stem}.pdf": path.read_text(encoding="utf-8").strip().split(PAGE_BREAK) for path in sorted(FOLDER.glob("*.txt"))}


def make_pdf(pages: list[str]) -> bytes:
    """PDF simples, so com texto. Ler um PDF de verdade tambem faz parte do que e avaliado."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{' '.join(f'{4 + 2 * i} 0 R' for i in range(len(pages)))}] /Count {len(pages)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for i, page in enumerate(pages):
        lines = [line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)") for line in page.splitlines()]
        stream = ("BT /F1 9 Tf 40 800 Td 14 TL\n" + "\n".join(f"({line}) Tj T*" for line in lines) + "\nET").encode("cp1252")
        objects += [
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {5 + 2 * i} 0 R >>".encode(),
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        ]
    body, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, item in enumerate(objects, start=1):
        offsets.append(len(body))
        body += b"%d 0 obj\n%s\nendobj\n" % (number, item)
    start = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    body += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    body += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, start)
    return bytes(body)


# Busca


class RememberedEmbeddings(Embeddings):
    """Os quatro jeitos de buscar usam a mesma leitura da pergunta, paga uma vez so."""

    def __init__(self, inner: Embeddings) -> None:
        self._inner = inner
        self._known: dict[str, list[float]] = {}

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        if text not in self._known:
            self._known[text] = self._inner.embed_query(text)
        return self._known[text]


class NoEmbeddings(Embeddings):
    """Sem IA todo texto fica igual: so a busca por palavras tem sentido."""

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0]


def fuse(rankings: Iterable[list[Document]], limit: int) -> list[Document]:
    """Fusao por posicao: sobe quem aparece bem colocado nas duas listas, sem uma tomar a vaga da outra."""
    points: dict[str, float] = defaultdict(float)
    known: dict[str, Document] = {}
    for ranking in rankings:
        for place, doc in enumerate(ranking, start=1):
            key = str(doc.metadata["chunk_id"])
            known[key] = doc
            points[key] += 1 / (_RRF + place)
    return [known[key] for key in sorted(points, key=lambda key: -points[key])][:limit]


def search_all(rag: RagService, question: str, names: Iterable[str]) -> dict[str, list[Document]]:
    manager = rag.vector_store_manager
    store = manager.load()
    assert store is not None
    ways: dict[str, Callable[[int], list[Document]]] = {
        WORDS: lambda k: [doc for doc, _ in manager._lexical_docstore_matches(store, question, limit=k)],
        MEANING: lambda k: store.similarity_search(question, k=k),
        CURRENT: lambda k: [doc for doc, _ in manager.similarity_search_with_score(question, k=k)],
        BALANCED: lambda k: fuse([ways[WORDS](_CANDIDATES), ways[MEANING](_CANDIDATES)], k),
    }
    return {name: ways[name](TOP) for name in names}


def place_of(proof: str, docs: list[Document]) -> int | None:
    """Posicao do primeiro trecho que traz a resposta, no tamanho em que ele chega ao agente."""
    wanted = plain_text(proof)
    texts = (plain_text(document_to_retrieved_source(doc).excerpt) for doc in docs)
    return next((place for place, text in enumerate(texts, start=1) if wanted in text), None)


def score_search(cases: list[dict[str, Any]], places: list[int | None]) -> dict[str, Any]:
    by_kind: dict[str, list[bool]] = defaultdict(list)
    for case, place in zip(cases, places, strict=True):
        by_kind[case["kind"]].append(place is not None and place <= 3)
    return {
        "total": len(places),
        **{f"top{n}": sum(place is not None and place <= n for place in places) for n in (1, 3, TOP)},
        "mrr": round(sum(1 / place for place in places if place) / len(places), 3) if places else None,
        "by_kind": {kind: [sum(hits), len(hits)] for kind, hits in by_kind.items()},
    }


def evaluate_search(
    rag: RagService, cases: list[dict[str, Any]], names: list[str], progress: Progress | None = None
) -> dict[str, Any]:
    answerable, done = [case for case in cases if case["proof"]], []
    places: dict[str, list[int | None]] = {name: [] for name in names}
    crowded, misses = 0, []
    for case in answerable:
        if progress and progress.stopped():
            break
        found = search_all(rag, case["question"], names)
        for name, docs in found.items():
            places[name].append(place_of(case["proof"], docs))
        done.append(case)
        # As palavras iguais encheram a lista, e nenhum trecho por significado pode entrar
        crowded += len(found[WORDS]) >= TOP
        main = CURRENT if CURRENT in names else WORDS
        if (place := places[main][-1]) is None or place > 3:
            misses.append({
                "id": case["id"], "question": case["question"], "kind": case["kind"], "place": place,
                "first": found[main][0].metadata["original_filename"] if found[main] else None,
            })
        if progress:
            progress.case_done(run._drain())
    return {
        "planned": len(answerable),
        "searches": {name: score_search(done, items) for name, items in places.items()},
        "crowded": crowded,
        "misses": misses,
    }


# Respostas


def as_conversation(case: dict[str, Any]) -> dict[str, Any]:
    expect = {"contains": case["contains"], "faithful": True} if case["proof"] else {"unknown": True, "faithful": True}
    return {
        "id": case["id"], "category": case["kind"], "agent": None, "hidden": False,
        "turns": [case["question"]], "proof": case["proof"], "expect": expect,
    }


def fault(item: dict[str, Any]) -> str | None:
    """De quem foi o erro: da busca, que nao trouxe o trecho, ou da resposta, que tinha o trecho e errou."""
    if item["passed"] is not False:
        return None
    return "busca" if item["found"] is False else "resposta"


def summarize_answers(results: list[dict[str, Any]], planned: int) -> dict[str, Any]:
    graded = [item for item in results if item["passed"] is not None]
    with_answer = [item for item in graded if item["found"] is not None]
    without = [item for item in graded if item["found"] is None]
    common = run.summarize(results)
    return {
        "planned": planned,
        "graded": len(graded),
        "errors": common["errors"],
        "right": [sum(item["passed"] for item in with_answer), len(with_answer)],
        "found": [sum(item["found"] for item in with_answer), len(with_answer)],
        "admitted": [sum(item["passed"] for item in without), len(without)],
        "faithful": [sum(item["checks"]["dado com origem"] is None for item in graded), len(graded)],
        "faults": {name: sum(fault(item) == name for item in graded) for name in ("busca", "resposta")},
        "seconds_per_message": common["seconds_per_message"],
        "cost_brl": common["cost_brl"],
    }


# Relatorio


def report(result: dict[str, Any]) -> str:
    search = result["search"]
    lines = [
        "# Avaliação da busca nos PDFs", "",
        f"Rodado em {datetime.fromisoformat(result['created_at']):%d/%m/%Y %H:%M}. "
        f"Leitura dos PDFs: {result['reader'] or 'sem IA'}. {result['pages']} páginas fictícias.", "",
        f"| Jeito de buscar | Trecho certo em 1º | Entre os 3 primeiros | Entre os {TOP} | MRR |", "| --- | ---: | ---: | ---: | ---: |",
    ]
    for name, s in search["searches"].items():
        lines.append(f"| {SEARCHES[name]} | {s['top1']}/{s['total']} | {s['top3']}/{s['total']} | {s[f'top{TOP}']}/{s['total']} | {s['mrr']} |")
    lines += [
        "", f"Em {search['crowded']} perguntas as palavras iguais ocuparam todas as vagas da busca da loja.",
        "", "## Entre os 3 primeiros, por tipo de pergunta", "",
        f"| Jeito de buscar | {' | '.join(KINDS[kind] for kind in list(KINDS)[:3])} |", "| --- | ---: | ---: | ---: |",
    ]
    for name, s in search["searches"].items():
        cells = ["/".join(map(str, s["by_kind"].get(kind, ["-"]))) for kind in list(KINDS)[:3]]
        lines.append(f"| {SEARCHES[name]} | {' | '.join(cells)} |")
    lines += ["", "## Trecho certo longe do topo", ""]
    lines += [f"- {miss['question']} ({miss['place'] or 'não achou'}; em 1º veio {miss['first']})" for miss in search["misses"]] or ["Nenhum."]
    if answers := result["answers"]:
        s = answers["summary"]
        lines += [
            "", f"## Respostas de {result['model']}", "",
            f"- Responderam certo: {s['right'][0]} de {s['right'][1]}",
            f"- O agente recebeu o trecho certo: {s['found'][0]} de {s['found'][1]}",
            f"- Admitiram que a loja não informa: {s['admitted'][0]} de {s['admitted'][1]}",
            f"- Sem número, link ou e-mail inventado: {s['faithful'][0]} de {s['faithful'][1]}",
            f"- Erros por causa da busca: {s['faults']['busca']}; por causa da resposta: {s['faults']['resposta']}",
            f"- Falhas da empresa de IA: {s['errors']}", "",
        ]
        for item in answers["results"]:
            if not item["passed"]:
                why = item["error"] or "; ".join(filter(None, item["checks"].values()))
                lines += [f"- `{item['id']}`: {why}", f"  - Cliente: {item['turns'][0]}"]
                lines += [f"  - IA: {' '.join(item['replies'][-1].split())}"] if item["replies"] else []
    return "\n".join(lines) + "\n"


def forecast(choice: run.Choice | None, reader: run.Choice, prices: dict[str, Any], *, paid: bool) -> dict[str, Any]:
    """Previsao da leitura dos PDFs e, com `choice`, das respostas."""
    cases = load_cases()
    size = sum(len(page) for pages in document_pages().values() for page in pages) + sum(len(c["question"]) for c in cases)
    search_cost = usage.estimate_cost_brl(reader[1], size // 4, 0, prices)
    answers = run.forecast(choice, sum(c["answer"] for c in cases), prices, paid=paid) if choice else None
    return {"search_cost_brl": search_cost, "answers": answers}


def evaluate(
    store: EvalStore, *, reader: run.Choice | None, choice: run.Choice | None, pace: run.Pace | None = None,
    prices: dict[str, Any] = run.FACTORY_PRICES, progress: Progress | None = None,
) -> dict[str, Any]:
    """Sem `reader` nada e chamado. Sem `choice` so a busca e medida."""
    cases, pages = load_cases(), document_pages()
    run._drain()
    embeddings = RememberedEmbeddings(build_embeddings(store.settings(Path("leitura.db")), reader)) if reader else NoEmbeddings()
    rag = store.add_documents({name: make_pdf(texts) for name, texts in pages.items()}, embeddings)
    if progress:
        progress.spend(run._drain())
    search = evaluate_search(rag, cases, list(SEARCHES) if reader else [WORDS], progress)
    answers = None
    if choice:
        if progress:
            progress.model(run.label(choice))
        asked = [as_conversation(case) for case in cases if case["answer"]]
        ran = run.run_model(store, asked, choice, pace=pace, prices=prices, progress=progress)
        results = [{**item, "fault": fault(item)} for item in ran["results"]]
        answers = {"summary": summarize_answers(results, len(asked)), "results": results}
    return {
        "created_at": datetime.now().astimezone().isoformat(),
        "reader": run.label(reader) if reader else None,
        "model": run.label(choice) if choice else None,
        "pages": sum(map(len, pages.values())),
        "search": search,
        "answers": answers,
    }


def save(result: dict[str, Any], folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"pdfs-{datetime.now():%Y%m%d-%H%M%S}.md"
    target.write_text(report(result), encoding="utf-8")
    target.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _reader(text: str) -> run.Choice:
    provider, _, model = text.partition(":")
    return clean_choice("documents", provider, model)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.evals.documents", description="Avalia a busca nos PDFs.")
    parser.add_argument("--so-palavras", action="store_true", help="só a busca por palavras, sem IA e sem custo")
    parser.add_argument("--leitor", type=_reader, default=DEFAULT_READER, metavar="EMPRESA:MODELO", help="modelo que lê os PDFs")
    parser.add_argument("-m", "--modelo", type=run.parse_choice, metavar="EMPRESA:MODELO", help="avalia também as respostas")
    parser.add_argument("--sem-espera", action="store_true", help="plano pago: não espera o limite gratuito")
    parser.add_argument("--saida", type=Path, default=run.RESULTS_DIR)
    parser.add_argument("--sim", action="store_true", help="confirma o gasto e roda de verdade")
    parser.add_argument("--painel", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    given: dict[str, Any] = json.loads(sys.stdin.read()) if args.painel else {}
    reader: run.Choice | None = None if args.so_palavras else args.leitor
    choice: run.Choice | None = None if args.so_palavras else args.modelo
    keys: dict[str, SecretStr] = {}
    prices = given.get("prices", run.FACTORY_PRICES)
    if reader:
        plan = forecast(choice, reader, prices, paid=True)
        print(f"Previsão: {run._money(plan['search_cost_brl'])} para ler os PDFs", end="")
        print(f" e {run._money(plan['answers']['cost_brl'])} para as respostas, no preço pago" if plan["answers"] else "")
        if not args.sim:
            print("Nada foi chamado. Para rodar de verdade, repita com --sim.")
            return 0
        keys = {name: SecretStr(key) for name, key in given["keys"].items()} if args.painel else run.load_keys()
        wanted = {reader[0], *([choice[0]] if choice else []), *(own["provider"] for own in given.get("agent_models", {}).values())}
        if missing := sorted(wanted - keys.keys()):
            print(f"Falta conectar a chave de: {', '.join(missing)} (Configurações > IA).")
            return 2
        keys = {name: key for name, key in keys.items() if name in wanted}
    run.forget_real_store()
    logging.disable(logging.CRITICAL)
    cases = load_cases()
    total = sum(bool(case["proof"]) for case in cases) + (sum(case["answer"] for case in cases) if choice else 0)
    progress = Progress(args.saida, total) if args.painel else None
    store = EvalStore(
        keys, given.get("skills"), given.get("instructions"), given.get("agent_models"),
        function_models={"documents": {"provider": reader[0], "model": reader[1]}} if reader else None,
        style=given.get("style"),
    )
    limits = run.minute_limit(choice[0], paid=args.sem_espera) if choice else None
    try:
        with only_ai_hosts():
            result = evaluate(
                store, reader=reader, choice=choice, pace=run.Pace(*limits) if limits else None, prices=prices, progress=progress,
            )
    except Exception as exc:
        reason = redact_sensitive_text(getattr(exc, "message", None) or str(exc))[:300]
        print(f"A avaliação parou: {reason}")
        if progress:
            progress.spend(run._drain())
            progress.fail(reason)
        return 1
    finally:
        store.close()
        logging.disable(logging.NOTSET)
    target = save(result, args.saida)
    if progress:
        progress.finish(target.stem)
    print(f"\n{target.read_text(encoding='utf-8')}\nRelatório: {target}")
    answers = result["answers"]
    return 1 if answers and answers["summary"]["graded"] < answers["summary"]["planned"] else 0


if __name__ == "__main__":
    sys.exit(main())
