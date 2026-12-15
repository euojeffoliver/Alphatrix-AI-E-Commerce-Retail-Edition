"""Verificacao de recursos multimodais dos modelos e validacao binaria (magic bytes) de uploads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from app.exceptions import DomainValidationError

_SAFE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]+")

ALLOWED_IMAGE_EXTENSIONS: Final[dict[str, str]] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

ALLOWED_AUDIO_EXTENSIONS: Final[dict[str, str]] = {
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".webm": "audio/webm",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
}


@dataclass(frozen=True)
class ModelCapabilities:
    """Explicit modality capability matrix for configured Gemini models."""

    model_name: str
    supports_text: bool
    supports_image_input: bool
    supports_audio_input: bool
    supports_native_audio_output: bool


def get_model_capabilities(model_name: str) -> ModelCapabilities:
    """Determine supported modalities for a Gemini model name without assuming universal support."""
    normalized = (model_name or "").strip().lower()

    # Gemini 3.x / 2.5 / 2.0 / 1.5 Flash & Pro models support text, image input, and audio input
    if any(
        normalized.startswith(prefix)
        for prefix in (
            "gemini-3",
            "models/gemini-3",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-2.0-flash",
            "gemini-1.5-flash",
            "gemini-1.5-pro",
            "models/gemini-2.5",
            "models/gemini-2.0",
            "models/gemini-1.5",
        )
    ):
        native_tts = "tts" in normalized or "native-audio" in normalized
        return ModelCapabilities(
            model_name=model_name,
            supports_text=True,
            supports_image_input=True,
            supports_audio_input=True,
            supports_native_audio_output=native_tts,
        )

    # Embedding or legacy text-only models do not support multimodal audio/vision input
    if "embedding" in normalized or "text-" in normalized:
        return ModelCapabilities(
            model_name=model_name,
            supports_text=True,
            supports_image_input=False,
            supports_audio_input=False,
            supports_native_audio_output=False,
        )

    # Conservative default for unrecognized model names
    return ModelCapabilities(
        model_name=model_name,
        supports_text=True,
        supports_image_input=True,
        supports_audio_input=False,
        supports_native_audio_output=False,
    )


def sanitize_media_filename(original_filename: str, fallback_ext: str) -> str:
    """Sanitize uploaded media filename to prevent path traversal."""
    base = Path(original_filename or f"media{fallback_ext}").name
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        cleaned = f"media{fallback_ext}"
    return cleaned[:160]


def _has_valid_image_magic(content: bytes, ext: str) -> bool:
    if ext == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext in {".jpg", ".jpeg"}:
        return content.startswith(b"\xff\xd8\xff")
    if ext == ".webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


def _has_valid_audio_magic(content: bytes, ext: str) -> bool:
    if ext == ".wav":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WAVE"
    if ext == ".mp3":
        return content.startswith(b"ID3") or (
            len(content) >= 2 and content[0] == 0xFF and (content[1] & 0xE0) == 0xE0
        )
    if ext == ".ogg":
        return content.startswith(b"OggS")
    if ext == ".webm":
        return content.startswith(b"\x1a\x45\xdf\xa3")
    if ext in {".m4a", ".mp4"}:
        return len(content) >= 12 and content[4:8] == b"ftyp"
    return False


def validate_image_upload(
    *, filename: str, content: bytes, max_size_bytes: int
) -> str:
    """Validate uploaded image extension, size limit, and binary magic signature.

    Returns the canonical MIME type.
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise DomainValidationError(
            "Unsupported image format. Allowed formats: PNG, JPG, JPEG, WEBP.",
            details={"filename": filename, "allowed": sorted(ALLOWED_IMAGE_EXTENSIONS.keys())},
        )
    if not content:
        raise DomainValidationError("Uploaded image file is empty", details={"filename": filename})
    if len(content) > max_size_bytes:
        raise DomainValidationError(
            "Image file exceeds maximum allowed upload size",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )
    if not _has_valid_image_magic(content, ext):
        raise DomainValidationError(
            f"Invalid binary signature for {ext} image file",
            details={"filename": filename, "extension": ext},
        )
    return ALLOWED_IMAGE_EXTENSIONS[ext]


def validate_audio_upload(
    *, filename: str, content: bytes, max_size_bytes: int
) -> str:
    """Validate uploaded audio extension, size limit, and binary magic signature.

    Returns the canonical MIME type.
    """
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise DomainValidationError(
            "Unsupported audio format. Allowed formats: WAV, MP3, OGG, WEBM, M4A.",
            details={"filename": filename, "allowed": sorted(ALLOWED_AUDIO_EXTENSIONS.keys())},
        )
    if not content:
        raise DomainValidationError("Uploaded audio file is empty", details={"filename": filename})
    if len(content) > max_size_bytes:
        raise DomainValidationError(
            "Audio file exceeds maximum allowed upload size",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )
    if not _has_valid_audio_magic(content, ext):
        raise DomainValidationError(
            f"Invalid binary signature for {ext} audio file",
            details={"filename": filename, "extension": ext},
        )
    return ALLOWED_AUDIO_EXTENSIONS[ext]
