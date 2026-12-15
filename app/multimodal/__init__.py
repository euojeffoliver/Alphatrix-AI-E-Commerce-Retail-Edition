"""Provider-agnostic multimodal package (Vision, Speech-to-Text, Text-to-Speech)."""

from app.multimodal.audio_stt import (
    FallbackSpeechToTextProvider,
    GeminiSpeechToTextProvider,
    SpeechToTextProvider,
    TranscriptionResult,
)
from app.multimodal.audio_tts import (
    LocalTextToSpeechProvider,
    MacOSSayTtsProvider,
    PortableWavFallbackTtsProvider,
    SpeechSynthesisResult,
    TextToSpeechProvider,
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
    "GeminiVisionProvider",
    "LocalTextToSpeechProvider",
    "MacOSSayTtsProvider",
    "ModelCapabilities",
    "OfflineMetadataVisionProvider",
    "PortableWavFallbackTtsProvider",
    "SpeechSynthesisResult",
    "SpeechToTextProvider",
    "TextToSpeechProvider",
    "TranscriptionResult",
    "VisionAnalysisResult",
    "VisionProvider",
    "get_model_capabilities",
    "sanitize_media_filename",
    "validate_audio_upload",
    "validate_image_upload",
]
