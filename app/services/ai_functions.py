"""Pesquisa, audio e leitura de PDFs em mais de uma empresa. Sem escolha no painel, tudo usa o Google."""

from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any

from app.config import Settings
from app.exceptions import ExternalServiceError
from app.services.ai_usage_service import metered_generate, record_usage
from app.services.llm_factory import (
    ANTHROPIC_URL,
    OPENAI_URL,
    function_choice,
    missing_key_error,
    provider_key,
)

_TIMEOUT = 60.0
_MAX_SOURCES = 5


@dataclass
class SearchResult:
    text: str
    sources: list[dict[str, str]] = field(default_factory=list)
    # Exigencia do Google: mostrar as sugestoes de pesquisa dele junto da resposta
    suggestions_html: str = ""


def _key(settings: Settings, provider: str, action: str) -> str:
    key = provider_key(settings, provider)
    if key is None:
        raise missing_key_error(provider, action)
    return key


def openai_client(settings: Settings, action: str) -> Any:
    from openai import OpenAI

    return OpenAI(api_key=_key(settings, "openai", action), base_url=OPENAI_URL, timeout=_TIMEOUT, max_retries=0)


def _source(url: Any, title: Any) -> dict[str, str] | None:
    link = str(url or "")
    if not link.startswith(("https://", "http://")):
        return None
    return {"url": link, "title": str(title or link)[:120]}


def _unique(sources: list[dict[str, str] | None]) -> list[dict[str, str]]:
    found = {item["url"]: item for item in sources if item}
    return list(found.values())[:_MAX_SOURCES]


def search_web(
    settings: Settings,
    *,
    query: str,
    instruction: str,
    client: Any = None,
    choice: tuple[str, str] | None = None,
) -> SearchResult:
    """Pesquisa na empresa escolhida. Erros do provedor sobem para quem chamou."""
    provider, model = choice or function_choice(settings, "search")
    if provider == "openai":
        return _search_openai(settings, model, query, instruction)
    if provider == "anthropic":
        return _search_anthropic(settings, model, query, instruction)
    return _search_google(settings, model, query, instruction, client)


def _search_google(
    settings: Settings, model: str, query: str, instruction: str, client: Any
) -> SearchResult:
    from google import genai
    from google.genai import types

    client = client or genai.Client(api_key=_key(settings, "google", "pesquisar na internet"))
    response = metered_generate(
        client,
        agent="pesquisa_web",
        model=model,
        contents=[query],
        config=types.GenerateContentConfig(
            system_instruction=instruction,
            tools=[types.Tool(google_search=types.GoogleSearch())],
            max_output_tokens=2048,
        ),
    )
    candidates = getattr(response, "candidates", None) or []
    metadata = getattr(candidates[0], "grounding_metadata", None) if candidates else None
    chunks = [getattr(item, "web", None) for item in getattr(metadata, "grounding_chunks", None) or []]
    entry_point = getattr(metadata, "search_entry_point", None)
    return SearchResult(
        text=str(getattr(response, "text", "") or "").strip(),
        sources=_unique([_source(getattr(w, "uri", ""), getattr(w, "title", "")) for w in chunks if w]),
        suggestions_html=str(getattr(entry_point, "rendered_content", "") or ""),
    )


def _search_openai(settings: Settings, model: str, query: str, instruction: str) -> SearchResult:
    client = openai_client(settings, "pesquisar na internet")
    started = time.perf_counter()
    try:
        response = client.responses.create(
            model=model,
            instructions=instruction,
            input=query,
            tools=[{"type": "web_search", "search_context_size": "low"}],
            tool_choice="required",
            max_output_tokens=8192,
            store=False,
        )
    except Exception as exc:
        record_usage(model=model, started=started, error=exc, agent="pesquisa_web")
        raise
    _record(model, response, started)
    texts: list[str] = []
    sources: list[dict[str, str] | None] = []
    for item in response.output:
        for part in getattr(item, "content", None) or []:
            text = getattr(part, "text", "") or ""
            cited = [a for a in getattr(part, "annotations", None) or [] if a.type == "url_citation"]
            sources += [_source(a.url, a.title) for a in cited]
            # O link ja aparece embaixo da resposta: tira a citacao do meio do texto
            for note in sorted(cited, key=lambda a: a.start_index, reverse=True):
                text = text[: note.start_index].rstrip(" (") + text[note.end_index :].lstrip(")")
            texts.append(text)
    return SearchResult(text="".join(texts).strip(), sources=_unique(sources))


def _search_anthropic(settings: Settings, model: str, query: str, instruction: str) -> SearchResult:
    from anthropic import Anthropic

    client = Anthropic(
        api_key=_key(settings, "anthropic", "pesquisar na internet"),
        base_url=ANTHROPIC_URL,
        timeout=_TIMEOUT,
        max_retries=0,
    )
    started = time.perf_counter()
    try:
        response = client.messages.create(
            model=model,
            max_tokens=8192,
            system=instruction,
            messages=[{"role": "user", "content": query}],
            tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
        )
    except Exception as exc:
        record_usage(model=model, started=started, error=exc, agent="pesquisa_web")
        raise
    _record(model, response, started)
    # Antes do resultado o modelo so avisa que vai pesquisar
    last = max((i for i, b in enumerate(response.content) if b.type == "web_search_tool_result"), default=-1)
    blocks = [b for b in response.content[last + 1 :] if b.type == "text"]
    cited = [c for b in blocks for c in getattr(b, "citations", None) or []]
    return SearchResult(
        text="".join(b.text for b in blocks).strip() if response.stop_reason == "end_turn" else "",
        sources=_unique([_source(getattr(c, "url", ""), getattr(c, "title", "")) for c in cited]),
    )


def _record(model: str, response: Any, started: float) -> None:
    usage = getattr(response, "usage", None)
    record_usage(
        model=model,
        input_tokens=getattr(usage, "input_tokens", 0),
        output_tokens=getattr(usage, "output_tokens", 0),
        started=started,
        agent="pesquisa_web",
    )


def transcribe_openai(
    settings: Settings, *, model: str, audio: bytes, mime_type: str, language: str
) -> str:
    """Transcricao na OpenAI. Cobrada por minuto, entao entra no medidor sem valor calculado."""
    client = openai_client(settings, "transcrever áudios")
    short = language.split("-")[0].lower()
    # O gpt-transcribe trocou `language` por uma lista
    options: dict[str, Any] = {"languages": [short]} if model == "gpt-transcribe" else {"language": short}
    extension = {"mpeg": "mp3", "mp4": "m4a", "x-wav": "wav"}.get(
        mime_type.rpartition("/")[2], mime_type.rpartition("/")[2]
    )
    started = time.perf_counter()
    try:
        response = client.audio.transcriptions.create(
            model=model, file=(f"audio.{extension}", audio, mime_type), **options
        )
    except Exception as exc:
        record_usage(model=model, started=started, error=exc, agent="audio")
        raise
    record_usage(model=model, started=started, agent="audio")
    return str(getattr(response, "text", "") or "").strip()


def build_embeddings(settings: Settings, choice: tuple[str, str] | None = None) -> Any:
    """Modelo que transforma os PDFs em busca por significado, com lotes e nova tentativa no limite."""
    from app.rag.embeddings import RateLimitedEmbeddings, get_embedding_model

    provider, model = choice or function_choice(settings, "documents")
    if provider != "openai":
        return get_embedding_model(settings, model=f"models/{model}")
    from langchain_openai import OpenAIEmbeddings

    inner = OpenAIEmbeddings(
        model=model,
        api_key=_key(settings, "openai", "ler os PDFs"),
        base_url=OPENAI_URL,
        timeout=_TIMEOUT,
        check_embedding_ctx_length=False,
    )
    return RateLimitedEmbeddings(inner, model_name=model, batch_delay_seconds=0.2)


def compare_texts(settings: Settings, choice: tuple[str, str]) -> str | None:
    """Um texto parecido precisa ficar mais perto do que um sem relacao."""
    vectors = build_embeddings(settings, choice).embed_documents(
        ["Papel sulfite A4 com 500 folhas", "Resma de folhas brancas para impressora", "Panela de pressão de alumínio"]
    )
    if len(vectors) != 3 or not all(vectors):
        raise ExternalServiceError("O modelo não devolveu a leitura dos textos.")
    base, near, far = vectors

    def closeness(other: list[float]) -> float:
        size = sum(x * x for x in other) ** 0.5 or 1.0
        return float(sum(a * b for a, b in zip(base, other, strict=True)) / size)

    return None if closeness(near) > closeness(far) else "O modelo não reconheceu textos parecidos."
