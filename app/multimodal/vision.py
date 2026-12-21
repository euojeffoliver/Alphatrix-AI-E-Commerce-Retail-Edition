"""Analise visual de fotos de produtos com Gemini (interface desacoplada de provedor)."""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.output_parsers import JsonOutputParser

from app.config import Settings, get_settings
from app.exceptions import DomainValidationError
from app.multimodal.capabilities import get_model_capabilities
from app.services.llm_factory import classify_gemini_error, get_chat_model

logger = logging.getLogger(__name__)


@dataclass
class VisionAnalysisResult:
    """Structured visual product identification payload passed to the Product Agent."""

    summary: str
    product_category: str
    visual_features: list[str] = field(default_factory=list)
    colors: list[str] = field(default_factory=list)
    materials: list[str] = field(default_factory=list)
    detected_keywords: str = ""
    image_kind: str = "product"  # "product" | "greeting" | "defect_exchange" | "other"
    provider: str = "unknown"
    is_live_ai: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VisionProvider(Protocol):
    """Provider-agnostic interface for image analysis."""

    provider_name: str

    def analyze_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        user_caption: str | None = None,
    ) -> VisionAnalysisResult: ...


class GeminiVisionProvider:
    """Multimodal image analysis backed by LangChain ChatGoogleGenerativeAI."""

    provider_name = "gemini_vision"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        llm: BaseChatModel | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._llm = llm

    def analyze_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        user_caption: str | None = None,
    ) -> VisionAnalysisResult:
        caps = get_model_capabilities(self.settings.gemini_llm_model)
        if not caps.supports_image_input:
            raise DomainValidationError(
                f"Configured model '{self.settings.gemini_llm_model}' does not support image input.",
                details={"model": self.settings.gemini_llm_model},
            )

        llm = self._llm or get_chat_model(self.settings, temperature=0.1)
        b64_image = base64.b64encode(image_bytes).decode("ascii")
        caption_note = f" Legenda enviada pelo cliente: '{user_caption}'." if user_caption else ""

        messages = [
            SystemMessage(
                content=(
                    "Você é um analisador visual de imagens enviadas no WhatsApp da loja ALPHATRIX.\n"
                    "Primeiro identifique se a imagem é um produto de varejo, uma imagem casual de cumprimento/feriado/figurinha "
                    "(ex.: 'Bom dia', 'Feliz Páscoa', 'Feliz Natal', meme, flores de saudação) ou foto de produto com defeito para troca.\n"
                    "Retorne APENAS um JSON válido com as chaves:\n"
                    "{\"image_kind\": \"product\"|\"greeting\"|\"defect_exchange\"|\"other\", "
                    "\"summary\": string em português, "
                    "\"product_category\": string, "
                    "\"visual_features\": [strings], "
                    "\"colors\": [strings], "
                    "\"materials\": [strings], "
                    "\"detected_keywords\": string curta de 1 a 3 palavras-chave para busca no catálogo (vazio se for greeting)}"
                )
            ),
            HumanMessage(
                content=[
                    {
                        "type": "text",
                        "text": f"Identifique o produto, características visuais, cores e materiais.{caption_note}",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64_image}"},
                    },
                ]
            ),
        ]

        try:
            ai_msg = llm.invoke(messages)
            parsed = JsonOutputParser().invoke(ai_msg)
        except Exception as exc:
            if "outputparser" not in type(exc).__name__.lower():
                raise classify_gemini_error(
                    exc,
                    context="analisar imagem com Gemini Vision",
                    model_name=self.settings.gemini_llm_model,
                ) from exc
            parsed = {"summary": getattr(ai_msg, "content", "") or "Imagem recebida."}

        raw_kind = str(parsed.get("image_kind") or "product").strip().lower()
        image_kind = raw_kind if raw_kind in {"product", "greeting", "defect_exchange", "other"} else "product"

        return VisionAnalysisResult(
            summary=str(parsed.get("summary") or "Imagem analisada via Gemini Vision."),
            product_category=str(parsed.get("product_category") or "geral"),
            visual_features=[str(x) for x in (parsed.get("visual_features") or [])],
            colors=[str(x) for x in (parsed.get("colors") or [])],
            materials=[str(x) for x in (parsed.get("materials") or [])],
            detected_keywords=str(parsed.get("detected_keywords") or (user_caption or "")).strip(),
            image_kind=image_kind,
            provider=self.provider_name,
            is_live_ai=True,
        )


class OfflineMetadataVisionProvider:
    """Transparent non-AI fallback used only when GOOGLE_API_KEY is absent."""

    provider_name = "offline_metadata_fallback"

    def analyze_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        user_caption: str | None = None,
    ) -> VisionAnalysisResult:
        caption = (user_caption or "").strip()
        tokens = [
            t
            for t in re.findall(r"[A-Za-zÀ-ÿ0-9-]+", caption)
            if len(t) >= 3 and t.lower() not in {"foto", "imagem", "esse", "essa", "quero", "produto"}
        ]
        keywords = tokens[0] if tokens else ""
        lower_cap = caption.lower()
        is_greeting_cap = any(
            kw in lower_cap
            for kw in ("bom dia", "boa tarde", "boa noite", "feliz natal", "feliz páscoa", "feliz pascoa", "figurinha")
        )
        return VisionAnalysisResult(
            summary=(
                f"Imagem recebida ({mime_type}, {len(image_bytes)} bytes). "
                "GOOGLE_API_KEY não configurada — análise visual por Gemini desabilitada; "
                "busca guiada pelos termos informados na legenda."
            ),
            product_category="saudacao" if is_greeting_cap else "indefinida_sem_gemini",
            visual_features=[f"mime={mime_type}", f"bytes={len(image_bytes)}"],
            colors=[],
            materials=[],
            detected_keywords="" if is_greeting_cap else keywords,
            image_kind="greeting" if is_greeting_cap else "product",
            provider=self.provider_name,
            is_live_ai=False,
        )
