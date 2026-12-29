"""Geracao estruturada de titulo e descricao comercial com protecao contra invencao de preco/estoque."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.output_parsers import JsonOutputParser

from app.config import Settings, get_settings
from app.multimodal.vision import VisionAnalysisResult
from app.services.ai_usage_service import usage_scope
from app.services.llm_factory import chat_choice, classify_gemini_error, get_chat_model

_CURRENCY_MENTION_RE = re.compile(
    r"(?:R\$\s*\d+(?:[.,]\d{1,2})?|\b\d+[.,]\d{2}\s*reais\b)",
    re.IGNORECASE,
)
_STOCK_MENTION_RE = re.compile(
    r"\b\d+\s*(?:unidades?|unid\.?|pe[çc]as?|em\s+estoque)\b",
    re.IGNORECASE,
)


def sanitize_no_invented_pricing_or_stock(text: str) -> str:
    """Remove mencoes de preco monetario ou saldo de estoque inventadas pelo modelo."""
    cleaned = _CURRENCY_MENTION_RE.sub("", text or "")
    cleaned = _STOCK_MENTION_RE.sub("", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" .,-;")


@dataclass
class CommercialCopyResult:
    """Resultado de titulo e descricao comercial gerados por IA sem alterar valores oficiais."""

    commercial_title: str
    commercial_description: str
    highlights: list[str] = field(default_factory=list)
    suggested_tags: list[str] = field(default_factory=list)
    provider: str = "gemini_copy"
    is_live_ai: bool = True


class CommercialCopyProvider(Protocol):
    """Contrato para geracao comercial de titulo e descricao de produto."""

    provider_name: str

    def generate_copy(
        self,
        *,
        product_name: str,
        sku: str,
        category_name: str | None,
        existing_description: str,
        vision: VisionAnalysisResult,
        manager_instructions: str | None = None,
    ) -> CommercialCopyResult: ...


class GeminiCommercialCopyProvider:
    """Gera titulo e copy comercial com a IA protegendo fatos visuais e proibindo precos/estoque."""

    provider_name = "gemini_copy"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        llm: BaseChatModel | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._llm = llm

    def generate_copy(
        self,
        *,
        product_name: str,
        sku: str,
        category_name: str | None,
        existing_description: str,
        vision: VisionAnalysisResult,
        manager_instructions: str | None = None,
    ) -> CommercialCopyResult:
        llm = self._llm or get_chat_model(self.settings, agent="texto_de_produto", temperature=0.25)
        instr = f"\nInstruções do gestor: {manager_instructions.strip()}" if manager_instructions else ""

        messages = [
            SystemMessage(
                content=(
                    "Você é especialista em copy comercial para e-commerce de varejo em português do Brasil.\n"
                    "Gere um título comercial objetivo e uma descrição clara baseada APENAS nos atributos visuais reais "
                    "e informações fornecidas pelo gestor.\n"
                    "REGRAS INVIOLÁVEIS:\n"
                    "1. NÃO invente valores monetários, descontos, promoções ou quantidades em estoque.\n"
                    "2. NÃO mencione números de preço (ex.: R$) ou unidades disponíveis.\n"
                    "3. Preserve material, cor e categoria reais observados.\n"
                    "Responda EXCLUSIVAMENTE com um JSON válido no formato:\n"
                    "{\"commercial_title\": string, \"commercial_description\": string, "
                    "\"highlights\": [strings], \"suggested_tags\": [strings]}"
                )
            ),
            HumanMessage(
                content=(
                    f"Produto base: {product_name}\n"
                    f"SKU: {sku}\n"
                    f"Categoria: {category_name or vision.product_category or 'Varejo'}\n"
                    f"Descrição atual do gestor: {existing_description}\n"
                    f"Análise visual: {vision.summary}\n"
                    f"Cores detectadas: {', '.join(vision.colors) or 'não informada'}\n"
                    f"Materiais detectados: {', '.join(vision.materials) or 'não informado'}\n"
                    f"Características visuais: {', '.join(vision.visual_features) or 'nenhuma'}"
                    f"{instr}"
                )
            ),
        ]

        try:
            with usage_scope(agent="texto_de_produto"):
                ai_msg = llm.invoke(messages)
            parsed: dict[str, Any] = JsonOutputParser().invoke(ai_msg)
        except Exception as exc:
            if "outputparser" not in type(exc).__name__.lower():
                raise classify_gemini_error(
                    exc,
                    context="gerar descrição comercial do produto",
                    model_name=chat_choice(self.settings, "texto_de_produto")[1],
                ) from exc
            parsed = {
                "commercial_title": product_name,
                "commercial_description": ai_msg.text or existing_description,
            }

        raw_title = str(parsed.get("commercial_title") or product_name).strip()
        raw_desc = str(parsed.get("commercial_description") or existing_description).strip()
        clean_title = sanitize_no_invented_pricing_or_stock(raw_title) or product_name
        clean_desc = sanitize_no_invented_pricing_or_stock(raw_desc) or existing_description

        highlights = [
            sanitize_no_invented_pricing_or_stock(str(x))
            for x in (parsed.get("highlights") or [])
            if str(x).strip()
        ]
        tags = [str(x).strip().lower() for x in (parsed.get("suggested_tags") or []) if str(x).strip()]

        return CommercialCopyResult(
            commercial_title=clean_title[:200],
            commercial_description=clean_desc[:4000],
            highlights=[h for h in highlights if h],
            suggested_tags=tags[:12],
            provider=self.provider_name,
            is_live_ai=True,
        )
