"""Sintese de voz (TTS) desacoplada de provedor com geracao local em WAV."""

from __future__ import annotations

import logging
import math
import secrets
import shutil
import struct
import subprocess
import tempfile
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

MAX_TTS_CHARS = 800


@dataclass
class SpeechSynthesisResult:
    """Generated audio response artifact decoupled from voice synthesis vendor."""

    filename: str
    file_path: str
    mime_type: str
    size_bytes: int
    provider: str
    voice: str
    is_spoken_audio: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class TextToSpeechProvider(Protocol):
    """Provider-agnostic interface for speech synthesis."""

    provider_name: str

    def synthesize(
        self,
        *,
        text: str,
        output_dir: Path,
        language: str = "pt-BR",
    ) -> SpeechSynthesisResult: ...


def _clean_text_for_speech(text: str) -> str:
    """Strip markdown markers, control characters, and leading option dashes safely."""
    cleaned = "".join(ch if (ch >= " " or ch in "\n\t") else " " for ch in text)
    cleaned = (
        cleaned.replace("**", "")
        .replace("__", "")
        .replace("`", "")
        .replace("#", "")
        .replace(">", "")
        .strip()
        .lstrip("-")
        .strip()
    )
    return cleaned[:MAX_TTS_CHARS] or "Olá! Como posso ajudar você hoje na ALPHATRIX?"


class MacOSSayTtsProvider:
    """Local zero-cost spoken WAV synthesis using macOS `/usr/bin/say` + `/usr/bin/afconvert`."""

    provider_name = "macos_say_tts"

    def __init__(self, *, voice: str | None = None) -> None:
        self._preferred_voice = voice

    @staticmethod
    def is_available() -> bool:
        return bool(shutil.which("say") and shutil.which("afconvert"))

    def _select_voice(self) -> str:
        if self._preferred_voice:
            return self._preferred_voice
        try:
            proc = subprocess.run(
                ["say", "-v", "?"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in proc.stdout.splitlines():
                if "pt_BR" in line or "pt-BR" in line:
                    return line.split()[0]
        except Exception:
            pass
        return "default"

    def synthesize(
        self,
        *,
        text: str,
        output_dir: Path,
        language: str = "pt-BR",
    ) -> SpeechSynthesisResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        spoken_text = _clean_text_for_speech(text)
        voice = self._select_voice()
        filename = f"tts_{secrets.token_hex(6)}.wav"
        wav_path = (output_dir / filename).resolve()

        with tempfile.TemporaryDirectory() as tmp_dir:
            aiff_path = Path(tmp_dir) / "speech.aiff"
            say_cmd = ["say", "-o", str(aiff_path)]
            if voice != "default":
                say_cmd.extend(["-v", voice])
            # End-of-options marker (`--`) prevents spoken text from being parsed as CLI flags
            say_cmd.extend(["--", spoken_text])

            subprocess.run(say_cmd, check=True, timeout=20, capture_output=True)
            subprocess.run(
                ["afconvert", "-f", "WAVE", "-d", "LEI16@22050", str(aiff_path), str(wav_path)],
                check=True,
                timeout=15,
                capture_output=True,
            )

        return SpeechSynthesisResult(
            filename=filename,
            file_path=str(wav_path),
            mime_type="audio/wav",
            size_bytes=wav_path.stat().st_size,
            provider=self.provider_name,
            voice=voice,
            is_spoken_audio=True,
        )


class PortableWavFallbackTtsProvider:
    """Portable pure-Python PCM WAV fallback when OS TTS binary is unavailable (e.g. Linux CI)."""

    provider_name = "portable_wav_fallback"

    def synthesize(
        self,
        *,
        text: str,
        output_dir: Path,
        language: str = "pt-BR",
    ) -> SpeechSynthesisResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        filename = f"tts_{secrets.token_hex(6)}.wav"
        wav_path = (output_dir / filename).resolve()

        sample_rate = 16000
        duration_sec = min(1.5, max(0.4, len(text) * 0.005))
        n_frames = int(sample_rate * duration_sec)
        freq = 440.0

        with wave.open(str(wav_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            frames = bytearray()
            for i in range(n_frames):
                envelope = math.sin(math.pi * i / max(1, n_frames))
                sample = int(4000 * envelope * math.sin(2 * math.pi * freq * i / sample_rate))
                frames.extend(struct.pack("<h", sample))
            wf.writeframes(bytes(frames))

        return SpeechSynthesisResult(
            filename=filename,
            file_path=str(wav_path),
            mime_type="audio/wav",
            size_bytes=wav_path.stat().st_size,
            provider=self.provider_name,
            voice="fallback_tone",
            is_spoken_audio=False,
        )


class LocalTextToSpeechProvider:
    """Composite zero-cost local TTS: uses real macOS speech when available, else portable WAV."""

    provider_name = "local_tts_auto"

    def __init__(self, *, prefer_os_speech: bool = True) -> None:
        self._macos = MacOSSayTtsProvider()
        self._fallback = PortableWavFallbackTtsProvider()
        self._prefer_os_speech = prefer_os_speech

    def synthesize(
        self,
        *,
        text: str,
        output_dir: Path,
        language: str = "pt-BR",
    ) -> SpeechSynthesisResult:
        if self._prefer_os_speech and self._macos.is_available():
            try:
                return self._macos.synthesize(text=text, output_dir=output_dir, language=language)
            except Exception as exc:
                logger.warning("macOS say TTS failed, using portable WAV fallback: %s", exc)
        return self._fallback.synthesize(text=text, output_dir=output_dir, language=language)
