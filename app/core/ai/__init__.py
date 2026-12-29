"""Modulo modular de geracao de imagens (Nano Banana / Gemini) e copy comercial."""

from app.core.ai.image_generation import (
    GeneratedImageResult,
    GeminiNanoBananaImageProvider,
    ImageGeneratorProvider,
    build_image_generator_provider,
)
from app.core.ai.product_copy import (
    CommercialCopyProvider,
    CommercialCopyResult,
    GeminiCommercialCopyProvider,
)

__all__ = [
    "CommercialCopyProvider",
    "CommercialCopyResult",
    "GeminiCommercialCopyProvider",
    "GeneratedImageResult",
    "GeminiNanoBananaImageProvider",
    "ImageGeneratorProvider",
    "build_image_generator_provider",
]
