"""Audio e foto do cliente viram texto aqui."""

from app.multimodal.audio_stt import (
    FallbackSpeechToTextProvider,
    GeminiSpeechToTextProvider,
    build_speech_to_text,
    SpeechToTextProvider,
    TranscriptionResult,
)
from app.multimodal.capabilities import (
    ModelCapabilities,
    get_model_capabilities,
    sanitize_media_filename,
    validate_audio_upload,
    validate_image_upload,
)
from app.multimodal.vision import (
    GeminiVisionProvider,
    OfflineMetadataVisionProvider,
    VisionAnalysisResult,
    VisionProvider,
)

__all__ = [
    "FallbackSpeechToTextProvider",
    "GeminiSpeechToTextProvider",
    "build_speech_to_text",
    "GeminiVisionProvider",
    "ModelCapabilities",
    "OfflineMetadataVisionProvider",
    "SpeechToTextProvider",
    "TranscriptionResult",
    "VisionAnalysisResult",
    "VisionProvider",
    "get_model_capabilities",
    "sanitize_media_filename",
    "validate_audio_upload",
    "validate_image_upload",
]
