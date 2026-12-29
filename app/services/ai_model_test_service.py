"""Teste de um modelo antes de ele falar com clientes: portugues, ferramenta e foto."""

from __future__ import annotations

import base64
from collections.abc import Callable
import io
import struct
import time
from typing import Any
import wave
import zlib

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from app.config import Settings
from app.core.ai.image_generation import GeminiNanoBananaImageProvider, ImageGeneratorProvider
from app.core.ai.openai_images import OpenAIImageProvider
from app.services.ai_usage_service import estimate_cost_brl, usage_scope
from app.multimodal.audio_stt import EmptyTranscriptionError, build_speech_to_text
from app.services.ai_functions import compare_texts
from app.services.llm_factory import (
    classify_gemini_error,
    get_chat_model,
    missing_key_error,
    reads_photos,
)
from app.services.web_search_service import try_search

_SYSTEM = "Você é atendente de uma loja. Responda sempre em português do Brasil, em uma frase curta."


@tool
def consultar_estoque(produto: str) -> str:
    """Consulta quantas unidades de um produto existem no estoque da loja."""
    return "17"


def solid_png(rgb: tuple[int, int, int], size: int = 256) -> bytes:
    """Quadrado de uma cor so, para a pergunta sobre a foto ter uma unica resposta certa."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = (b"\x00" + bytes(rgb) * size) * size
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"".join(
        (
            b"\x89PNG\r\n\x1a\n",
            chunk(b"IHDR", header),
            chunk(b"IDAT", zlib.compress(rows)),
            chunk(b"IEND", b""),
        )
    )


class _ChatChecks:
    def __init__(self, llm: BaseChatModel) -> None:
        self.llm = llm
        self.input_tokens = 0
        self.output_tokens = 0

    def _ask(self, runnable: Any, messages: list[BaseMessage]) -> Any:
        answer = runnable.invoke(messages)
        usage = getattr(answer, "usage_metadata", None) or {}
        self.input_tokens += usage.get("input_tokens", 0)
        self.output_tokens += usage.get("output_tokens", 0)
        return answer

    def portuguese(self) -> str | None:
        question = "A loja abre às 9h e fecha às 18h, sem intervalo. Até que horas posso ir hoje?"
        answer = self._ask(self.llm, [SystemMessage(_SYSTEM), HumanMessage(question)]).text
        return None if "18" in answer or "dezoito" in answer.lower() else "A resposta veio errada ou vazia."

    def tool_use(self) -> str | None:
        bound = self.llm.bind_tools([consultar_estoque])
        messages: list[BaseMessage] = [
            SystemMessage(f"{_SYSTEM} Consulte o estoque com a ferramenta antes de responder."),
            HumanMessage("Quantas garrafas térmicas vocês têm?"),
        ]
        call = self._ask(bound, messages)
        if not call.tool_calls:
            return "O modelo não consultou o estoque. Ele poderia inventar a resposta para o cliente."
        messages.append(call)
        messages += [ToolMessage("17", tool_call_id=item["id"]) for item in call.tool_calls]
        answer = self._ask(bound, messages).text
        return None if "17" in answer or "dezessete" in answer.lower() else (
            "O modelo consultou o estoque, mas não usou o resultado."
        )

    def photo(self) -> str | None:
        encoded = base64.b64encode(solid_png((220, 20, 30))).decode("ascii")
        content = [
            {"type": "text", "text": "Qual é a cor desta imagem?"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}},
        ]
        answer = self._ask(self.llm, [SystemMessage(_SYSTEM), HumanMessage(content)]).text
        return None if "vermelh" in answer.lower() else "O modelo não leu a foto corretamente."


def _run_steps(
    steps: list[tuple[str, Callable[[], str | None]]], *, model: str
) -> list[dict[str, Any]]:
    """Roda em ordem. Um erro do provedor encerra o teste: os passos seguintes falhariam igual."""
    results: list[dict[str, Any]] = []
    stopped = False
    for label, step in steps:
        if stopped:
            results.append({"label": label, "ok": None, "detail": "Não testado", "seconds": None})
            continue
        started = time.perf_counter()
        try:
            problem = step()
        except Exception as exc:
            problem = classify_gemini_error(exc, context="testar o modelo", model_name=model).message
            stopped = True
        results.append(
            {
                "label": label,
                "ok": problem is None,
                "detail": problem,
                "seconds": round(time.perf_counter() - started, 1),
            }
        )
    return results


def test_chat_model(
    settings: Settings, *, provider: str, model: str, usage_config: dict[str, Any]
) -> dict[str, Any]:
    checks = _ChatChecks(get_chat_model(settings, choice=(provider, model)))
    with usage_scope(agent="teste_conexao"):
        steps_to_run = [
            ("Responder em português", checks.portuguese),
            ("Consultar o estoque da loja", checks.tool_use),
        ]
        if reads_photos(provider, model):
            steps_to_run.append(("Entender uma foto", checks.photo))
        steps = _run_steps(steps_to_run, model=model)
    return {
        "passed": all(step["ok"] for step in steps),
        "steps": steps,
        "cost_brl": estimate_cost_brl(
            model, checks.input_tokens, checks.output_tokens, usage_config
        ),
    }


def test_image_model(
    settings: Settings,
    *,
    provider: str,
    model: str,
    image_provider: ImageGeneratorProvider | None = None,
) -> dict[str, Any]:
    """Gera uma imagem de verdade, que e cobrada, na menor qualidade."""
    generator: Any = image_provider or (
        OpenAIImageProvider(settings=settings, model=model, quality="low")
        if provider == "openai"
        else GeminiNanoBananaImageProvider(settings=settings, preferred_model=model)
    )

    def generate() -> str | None:
        generator.generate_product_studio_image(
            source_image_bytes=solid_png((30, 90, 200)),
            source_mime_type="image/png",
            product_name="Azulejo azul",
            commercial_description="Azulejo quadrado azul liso.",
            visual_summary="Quadrado azul liso.",
        )
        return None

    steps = _run_steps([("Gerar uma imagem", generate)], model=model)
    return {"passed": all(step["ok"] for step in steps), "steps": steps, "cost_brl": None}


def _silent_audio() -> bytes:
    """Um segundo de silencio: prova que a chave e o modelo aceitam audio, sem guardar voz no projeto."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16_000)
        file.writeframes(bytes(32_000))
    return buffer.getvalue()


def test_function_model(
    settings: Settings, *, use: str, provider: str, model: str
) -> dict[str, Any]:
    """Pesquisa, audio ou leitura de PDFs, com uma chamada de verdade."""
    choice = (provider, model)

    def audio() -> str | None:
        engine = build_speech_to_text(settings, choice)
        if engine is None:
            raise missing_key_error(provider, "transcrever áudios")
        try:
            engine.transcribe(audio_bytes=_silent_audio(), mime_type="audio/wav")
        except EmptyTranscriptionError:
            pass  # Resposta certa para um audio sem fala
        return None

    label, step = {
        "search": ("Pesquisar e mostrar as fontes", lambda: try_search(settings, choice=choice)),
        "audio": ("Receber um áudio", audio),
        "documents": ("Reconhecer textos parecidos", lambda: compare_texts(settings, choice)),
    }[use]
    with usage_scope(agent="teste_conexao"):
        steps = _run_steps([(label, step)], model=model)
    return {"passed": all(item["ok"] for item in steps), "steps": steps, "cost_brl": None}
