"""Verificacao de recursos multimodais dos modelos e validacao binaria (magic bytes) de uploads."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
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

ALLOWED_FAVICON_EXTENSIONS: Final[dict[str, str]] = {
    **ALLOWED_IMAGE_EXTENSIONS,
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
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
    """O que o modelo aceita: texto, imagem e audio."""

    model_name: str
    supports_text: bool
    supports_image_input: bool
    supports_audio_input: bool


def get_model_capabilities(model_name: str) -> ModelCapabilities:
    normalized = (model_name or "").strip().lower()

    # Os Gemini de conversa leem texto, imagem e audio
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
        return ModelCapabilities(
            model_name=model_name,
            supports_text=True,
            supports_image_input=True,
            supports_audio_input=True,
        )

    # Modelos de vetor e os antigos so de texto
    if "embedding" in normalized or "text-" in normalized:
        return ModelCapabilities(
            model_name=model_name,
            supports_text=True,
            supports_image_input=False,
            supports_audio_input=False,
        )

    # Modelo desconhecido: na duvida, so texto
    return ModelCapabilities(
        model_name=model_name,
        supports_text=True,
        supports_image_input=True,
        supports_audio_input=False,
    )


def sanitize_media_filename(original_filename: str, fallback_ext: str) -> str:
    """Deixa so o nome do arquivo, sem pasta, para ninguem gravar fora do lugar."""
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
    """Confere extensao, tamanho e os primeiros bytes da imagem. Devolve o tipo real dela."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise DomainValidationError(
            "Unsupported image format. Allowed formats: PNG, JPG, JPEG, WEBP.",
            details={"filename": filename, "allowed": sorted(ALLOWED_IMAGE_EXTENSIONS.keys())},
        )
    if not content:
        raise DomainValidationError("A imagem está vazia.", details={"filename": filename})
    if len(content) > max_size_bytes:
        raise DomainValidationError(
            "Image file exceeds maximum allowed upload size",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )
    if not _has_valid_image_magic(content, ext):
        raise DomainValidationError(
            f"O arquivo não é {ext} de verdade.",
            details={"filename": filename, "extension": ext},
        )
    return ALLOWED_IMAGE_EXTENSIONS[ext]


_SAFE_SVG_TAGS: Final[frozenset[str]] = frozenset(
    {
        "svg",
        "g",
        "path",
        "circle",
        "rect",
        "line",
        "polyline",
        "polygon",
        "ellipse",
        "defs",
        "lineargradient",
        "radialgradient",
        "stop",
        "title",
        "desc",
    }
)


def _validate_safe_svg_bytes(content: bytes, *, filename: str) -> None:
    """SVG pode carregar codigo. So passam as tags e os atributos de desenho."""
    text = content.decode("utf-8", errors="ignore")
    lowered = text.lower()
    if "<svg" not in lowered:
        raise DomainValidationError("Arquivo SVG inválido para favicon.", details={"filename": filename})

    forbidden_markers = (
        "<!doctype",
        "<!entity",
        "<![cdata[",
        "<?",
        "<script",
        "<foreignobject",
        "<iframe",
        "<object",
        "<embed",
        "<link",
        "<meta",
        "<style",
        "<animate",
        "<set",
        "<use",
        "javascript:",
        "vbscript:",
        "data:",
        "&#",
    )
    if any(bad in lowered for bad in forbidden_markers) or re.search(r"\bon[a-z]+\s*=", lowered):
        raise DomainValidationError(
            "SVG contém elementos não permitidos por segurança.",
            details={"filename": filename},
        )

    try:
        # DOCTYPE e ENTITY, que abrem o ataque por XML, ja foram recusados acima
        root = ET.fromstring(text)  # nosec B314
    except ET.ParseError as exc:
        raise DomainValidationError(
            "Arquivo SVG malformado.",
            details={"filename": filename},
        ) from exc

    def _local_name(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].strip().lower()

    if _local_name(root.tag) != "svg":
        raise DomainValidationError("Arquivo SVG inválido para favicon.", details={"filename": filename})

    for elem in root.iter():
        if _local_name(elem.tag) not in _SAFE_SVG_TAGS:
            raise DomainValidationError(
                "SVG contém tag não autorizada por segurança.",
                details={"filename": filename, "tag": _local_name(elem.tag)},
            )
        for attr_name, attr_val in elem.attrib.items():
            clean_attr = _local_name(attr_name)
            val_low = str(attr_val).lower()
            if (
                clean_attr.startswith("on")
                or clean_attr in {"href", "style"}
                or "javascript:" in val_low
                or "data:" in val_low
                or "url(" in val_low
            ):
                raise DomainValidationError(
                    "SVG contém atributo ou referência potencialmente insegura.",
                    details={"filename": filename, "attribute": clean_attr},
                )


def validate_favicon_upload(
    *, filename: str, content: bytes, max_size_bytes: int = 2 * 1024 * 1024
) -> str:
    """Valida upload de favicon (.png, .jpg, .webp, .ico, .svg seguro)."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_FAVICON_EXTENSIONS:
        raise DomainValidationError(
            "Formato de ícone não suportado. Use PNG, JPG, WEBP, ICO ou SVG.",
            details={"filename": filename, "allowed": sorted(ALLOWED_FAVICON_EXTENSIONS.keys())},
        )
    if not content:
        raise DomainValidationError("Arquivo de ícone vazio.", details={"filename": filename})
    bounded_max = min(max_size_bytes, 2 * 1024 * 1024)
    if len(content) > bounded_max:
        raise DomainValidationError(
            "Ícone excede o tamanho máximo permitido (2 MB).",
            details={"file_size_bytes": len(content), "max_size_bytes": bounded_max},
        )
    if ext == ".ico":
        if not (content.startswith(b"\x00\x00\x01\x00") or content.startswith(b"\x00\x00\x02\x00")):
            raise DomainValidationError("Assinatura binária inválida para arquivo .ico.", details={"filename": filename})
        return ALLOWED_FAVICON_EXTENSIONS[ext]
    if ext == ".svg":
        _validate_safe_svg_bytes(content, filename=filename)
        return ALLOWED_FAVICON_EXTENSIONS[ext]
    if not _has_valid_image_magic(content, ext):
        raise DomainValidationError(
            f"Assinatura binária inválida para ícone {ext}.",
            details={"filename": filename, "extension": ext},
        )
    return ALLOWED_FAVICON_EXTENSIONS[ext]


def validate_audio_upload(
    *, filename: str, content: bytes, max_size_bytes: int
) -> str:
    """Confere extensao, tamanho e os primeiros bytes do audio. Devolve o tipo real dele."""
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise DomainValidationError(
            "Unsupported audio format. Allowed formats: WAV, MP3, OGG, WEBM, M4A.",
            details={"filename": filename, "allowed": sorted(ALLOWED_AUDIO_EXTENSIONS.keys())},
        )
    if not content:
        raise DomainValidationError("O áudio está vazio.", details={"filename": filename})
    if len(content) > max_size_bytes:
        raise DomainValidationError(
            "Audio file exceeds maximum allowed upload size",
            details={"file_size_bytes": len(content), "max_size_bytes": max_size_bytes},
        )
    if not _has_valid_audio_magic(content, ext):
        raise DomainValidationError(
            f"O arquivo não é {ext} de verdade.",
            details={"filename": filename, "extension": ext},
        )
    return ALLOWED_AUDIO_EXTENSIONS[ext]
