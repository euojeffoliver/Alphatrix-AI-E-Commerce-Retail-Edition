"""Geracao e edicao de imagens com a OpenAI, no mesmo contrato do provedor do Google."""

from __future__ import annotations

import base64
import binascii
import time
from typing import Any

from app.config import Settings
from app.core.ai.image_generation import (
    GeneratedImageResult,
    build_brand_logo_prompt,
    build_nano_banana_prompt,
)
from app.exceptions import ExternalServiceError
from app.services.ai_usage_service import record_usage
from app.services.llm_factory import (
    OPENAI_URL,
    classify_gemini_error,
    missing_key_error,
    provider_key,
)


class OpenAIImageProvider:
    """Imagens de produto e logotipo pela API de imagens da OpenAI."""

    provider_name = "openai_images"

    def __init__(
        self, *, settings: Settings, model: str, quality: str = "medium", client: Any | None = None
    ) -> None:
        self.settings = settings
        self.model = model
        self.quality = quality
        self._client = client

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        key = provider_key(self.settings, "openai")
        if key is None:
            raise missing_key_error("openai", "gerar imagens")
        from openai import OpenAI

        # Uma imagem pode levar mais de um minuto; sem nova tentativa para nao cobrar duas vezes
        return OpenAI(api_key=key, base_url=OPENAI_URL, timeout=180.0, max_retries=0)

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
        return self._run(prompt, "gerar imagem do produto", source_image_bytes, source_mime_type)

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
        prompt = build_brand_logo_prompt(
            brand_name=brand_name,
            tagline=tagline,
            prompt_description=prompt_description,
            style_hint=style_hint,
            colors_hint=colors_hint,
        )
        return self._run(prompt, "gerar logotipo", reference_image_bytes, reference_mime_type)

    def _run(
        self, prompt: str, context: str, image: bytes | None, mime_type: str | None
    ) -> GeneratedImageResult:
        images = self._get_client().images
        options = {
            "model": self.model,
            "prompt": prompt,
            "quality": self.quality,
            "size": "1024x1024",
            "output_format": "png",
        }
        started = time.perf_counter()
        try:
            if image and mime_type:
                name = f"foto.{mime_type.rpartition('/')[2]}"
                response = images.edit(image=(name, image, mime_type), **options)
            else:
                response = images.generate(**options)
        except Exception as exc:
            record_usage(model=self.model, started=started, error=exc, agent="imagens")
            raise classify_gemini_error(exc, context=context, model_name=self.model) from exc
        usage = getattr(response, "usage", None)
        record_usage(
            model=self.model,
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            started=started,
            agent="imagens",
        )
        encoded = response.data[0].b64_json if response.data else None
        try:
            content = base64.b64decode(encoded or "", validate=True)
        except binascii.Error:
            content = b""
        if not content:
            raise ExternalServiceError(
                "A OpenAI não devolveu a imagem.", details={"model": self.model, "ai_provider": "openai"}
            )
        return GeneratedImageResult(
            image_bytes=content,
            mime_type="image/png",
            provider=self.provider_name,
            model_name=self.model,
            prompt_used=prompt,
            is_live_ai=True,
        )
