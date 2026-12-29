"""Integracao modular de geracao/edicao de imagens de produto (Nano Banana / Google GenAI)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from google import genai
from google.genai import types

from app.config import Settings, get_settings
from app.exceptions import ConfigurationError, ExternalServiceError
from app.services.ai_usage_service import metered_generate
from app.services.llm_factory import classify_gemini_error

NANO_BANANA_CANDIDATE_MODELS: tuple[str, ...] = (
    "gemini-2.5-flash-image",
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-lite-image",
    "gemini-nano-banana-3",
    "gemini-nano-banana-2.1",
    "gemini-3-pro-image",
)


_STYLE_GUIDES: dict[str, str] = {
    "clean_studio": (
        "Fundo claro neutro de estúdio e-commerce (#F8FAFC), iluminação suave profissional de catálogo, "
        "sombra de contato natural e realista sob o produto."
    ),
    "warm_editorial": (
        "Cenário minimalista de estúdio com superfície clara limpa, luz lateral suave de catálogo, "
        "alta nitidez comercial sem poluição visual."
    ),
    "hero_white": (
        "Recorte limpo em fundo branco puro de vitrine (#FFFFFF) com sombra sutil na base e contraste equilibrado."
    ),
}

_LOGO_STYLE_GUIDES: dict[str, str] = {
    "minimal_modern": (
        "Logotipo vetorial minimalista de marca de varejo premium, símbolo geométrico limpo, tipografia moderna, "
        "composicao centralizada em fundo neutro liso, sem excesso de texturas ou efeitos 3D pesados."
    ),
    "emblem_luxury": (
        "Monograma e emblema contemporâneo sofisticado com traços precisos, equilíbrio geométrico e leitura nítida "
        "em avatar quadrado e cabeçalho horizontal."
    ),
    "tech_retail": (
        "Identidade visual tecnológica de alta precisão, formas angulares limpas, alto contraste e estética flat profissional."
    ),
}


@dataclass
class GeneratedImageResult:
    image_bytes: bytes
    mime_type: str
    provider: str
    model_name: str
    prompt_used: str
    is_live_ai: bool = True


class ImageGeneratorProvider(Protocol):
    """Contrato desacoplado para provedores de edicao/geracao de imagens de produto."""

    provider_name: str

    def generate_product_studio_image(
        self,
        *,
        source_image_bytes: bytes,
        source_mime_type: str,
        product_name: str,
        commercial_description: str,
        visual_summary: str,
        style_hint: str = "clean_studio",
        instructions: str | None = None,
        custom_prompt: str | None = None,
    ) -> GeneratedImageResult: ...


def build_nano_banana_prompt(
    *,
    product_name: str,
    visual_summary: str,
    commercial_description: str,
    style_hint: str = "clean_studio",
    instructions: str | None = None,
    custom_prompt: str | None = None,
) -> str:
    """Constroi prompt comercial preservando identidade fisica do item e vetando inventar precos."""
    style_desc = _STYLE_GUIDES.get(style_hint, _STYLE_GUIDES["clean_studio"])
    extra = f" Instrucao adicional do gestor: {instructions.strip()}." if instructions else ""
    if custom_prompt and custom_prompt.strip():
        return (
            f"{custom_prompt.strip()}{extra}\n"
            f"Produto oficial: {product_name}.\n"
            f"Contexto visual original: {visual_summary}.\n"
            "REGRAS OBRIGATORIAS:\n"
            "1. Preserve fielmente a identidade fisica exata do produto original: formato, proporcoes, cores, rotulos e material.\n"
            "2. Nao troque de modelo nem adicione pecas inexistentes.\n"
            "3. PROIBIDO inserir etiquetas de preco, valores em reais, porcentagens de desconto ou quantidades de estoque."
        )
    return (
        "Edite a fotografia original do produto para uma foto profissional de vitrine de e-commerce.\n"
        f"Produto oficial: {product_name}.\n"
        f"Contexto visual: {visual_summary}.\n"
        f"Descricao comercial: {commercial_description[:280]}.\n"
        f"Estilo fotografico: {style_desc}.{extra}\n"
        "REGRAS OBRIGATORIAS:\n"
        "1. Preserve fielmente a identidade fisica exata do produto original: formato, proporcoes, cores, "
        "rotulos, logotipos, botoes, texturas e material.\n"
        "2. Nao troque de modelo nem adicione pecas ou acessorios inexistentes.\n"
        "3. PROIBIDO inserir etiquetas de preco, valores em reais, porcentagens de desconto, banners ou quantidades de estoque."
    )


def build_brand_logo_prompt(
    *,
    brand_name: str,
    tagline: str | None = None,
    prompt_description: str = "",
    style_hint: str = "minimal_modern",
    colors_hint: list[str] | None = None,
) -> str:
    """Constroi prompt para criacao de logotipo comercial escalavel via Nano Banana."""
    style_desc = _LOGO_STYLE_GUIDES.get(style_hint, _LOGO_STYLE_GUIDES["minimal_modern"])
    palette_line = (
        f"Paleta sugerida em HEX: {', '.join(colors_hint)}.\n" if colors_hint else ""
    )
    tagline_line = f"Slogan de apoio (opcional no layout): {tagline.strip()}.\n" if tagline else ""
    brief = (prompt_description or "").strip() or f"Logotipo moderno e memoravel para a marca {brand_name}."
    return (
        f"Crie uma proposta profissional de logotipo comercial para a empresa '{brand_name}'.\n"
        f"Direcao criativa do administrador: {brief}\n"
        f"{tagline_line}"
        f"{palette_line}"
        f"Direcao estetica: {style_desc}\n"
        "REGRAS OBRIGATORIAS:\n"
        "1. Design vetorial limpo, alta legibilidade do simbolo e do nome da marca, fundo solido claro ou neutro sem fotos de mockup.\n"
        "2. Nao incluir textos aleatorios, marcas d'agua ou elementos poluidos."
    )


def _extract_image_part(response: Any) -> tuple[bytes, str] | None:
    """Extrai primeiro bloco binario de imagem de resposta GenerateContentResponse."""
    candidates = getattr(response, "candidates", None) or []
    for cand in candidates:
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            inline = getattr(part, "inline_data", None)
            if inline is None:
                continue
            data = getattr(inline, "data", None)
            mime_type = str(getattr(inline, "mime_type", None) or "image/png").lower()
            if isinstance(data, (bytes, bytearray)) and len(data) > 0 and mime_type.startswith("image/"):
                return bytes(data), mime_type
    return None


class GeminiNanoBananaImageProvider:
    """Provedor modular de imagens via Google GenAI SDK. Usa so o modelo escolhido: outro pode custar mais."""

    provider_name = "nano_banana_gemini"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        client: Any | None = None,
        preferred_model: str | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client
        self.preferred_model = preferred_model

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        raw_key = self.settings.google_api_key.get_secret_value() if self.settings.google_api_key else ""
        if not raw_key:
            raise ConfigurationError(
                "Erro de API KEY: configure GOOGLE_API_KEY no arquivo .env para usar o gerador de imagens Nano Banana.",
                details={"missing_env": "GOOGLE_API_KEY", "model": self.preferred_model or self.settings.gemini_image_model},
            )
        return genai.Client(api_key=raw_key)

    def generate_product_studio_image(
        self,
        *,
        source_image_bytes: bytes,
        source_mime_type: str,
        product_name: str,
        commercial_description: str,
        visual_summary: str,
        style_hint: str = "clean_studio",
        instructions: str | None = None,
        custom_prompt: str | None = None,
    ) -> GeneratedImageResult:
        prompt = build_nano_banana_prompt(
            product_name=product_name,
            visual_summary=visual_summary,
            commercial_description=commercial_description,
            style_hint=style_hint,
            instructions=instructions,
            custom_prompt=custom_prompt,
        )
        return self._generate_with_contents(
            contents=[
                prompt,
                types.Part.from_bytes(data=source_image_bytes, mime_type=source_mime_type),
            ],
            prompt_used=prompt,
            error_context="gerar imagem comercial com Nano Banana",
            temperature=0.2,
        )

    def generate_brand_logo(
        self,
        *,
        brand_name: str,
        tagline: str | None = None,
        prompt_description: str = "",
        style_hint: str = "minimal_modern",
        colors_hint: list[str] | None = None,
        reference_image_bytes: bytes | None = None,
        reference_mime_type: str | None = None,
    ) -> GeneratedImageResult:
        """Gera proposta visual de logotipo comercial via Nano Banana."""
        prompt = build_brand_logo_prompt(
            brand_name=brand_name,
            tagline=tagline,
            prompt_description=prompt_description,
            style_hint=style_hint,
            colors_hint=colors_hint,
        )
        contents: list[Any] = [prompt]
        if reference_image_bytes and reference_mime_type:
            contents.append(types.Part.from_bytes(data=reference_image_bytes, mime_type=reference_mime_type))
        return self._generate_with_contents(
            contents=contents,
            prompt_used=prompt,
            error_context="gerar logotipo com Nano Banana",
            temperature=0.35,
        )

    def _generate_with_contents(
        self,
        *,
        contents: list[Any],
        prompt_used: str,
        error_context: str,
        temperature: float,
    ) -> GeneratedImageResult:
        model_name = (self.preferred_model or self.settings.gemini_image_model).strip()
        try:
            response = metered_generate(
                self._get_client(),
                agent="imagens",
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE", "TEXT"],
                    temperature=temperature,
                ),
                # A lista de modelos ja e a segunda chance da imagem
                retry=False,
            )
        except Exception as exc:
            raise classify_gemini_error(exc, context=error_context, model_name=model_name) from exc

        extracted = _extract_image_part(response)
        if extracted is None:
            raise ExternalServiceError(
                "O modelo respondeu sem nenhuma imagem.", details={"model": model_name}
            )
        img_bytes, out_mime = extracted
        return GeneratedImageResult(
            image_bytes=img_bytes,
            mime_type=out_mime,
            provider=self.provider_name,
            model_name=model_name,
            prompt_used=prompt_used,
            is_live_ai=True,
        )


def build_image_generator_provider(
    settings: Settings | None = None,
    *,
    preferred_model: str | None = None,
) -> ImageGeneratorProvider:
    """Provedor de imagens escolhido no painel. `preferred_model` so vale para o Google."""
    resolved = settings or get_settings()
    if resolved.ai_image_provider == "openai" and resolved.ai_image_model:
        from app.core.ai.openai_images import OpenAIImageProvider

        return OpenAIImageProvider(settings=resolved, model=resolved.ai_image_model)
    return GeminiNanoBananaImageProvider(settings=resolved, preferred_model=preferred_model)
