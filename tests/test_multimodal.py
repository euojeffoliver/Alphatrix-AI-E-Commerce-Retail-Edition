"""Testes multimodais: validacao de imagem/audio, visao e transcricao STT."""

from __future__ import annotations

import io
import json
import os
import struct
import time
import wave
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.config import Settings
from app.exceptions import ConfigurationError, DomainValidationError
from tests.seed_fixtures import seed_database
from app.multimodal.audio_stt import FallbackSpeechToTextProvider, TranscriptionResult
from app.multimodal.capabilities import (
    get_model_capabilities,
    validate_audio_upload,
    validate_image_upload,
)
from app.agents.chat_service import ChatService
from app.multimodal.vision import GeminiVisionProvider, VisionAnalysisResult
from app.rag.rag_service import RagService
from app.services.multimodal_service import MultimodalService
from tests.test_rag import DeterministicTokenEmbeddings


def make_minimal_png() -> bytes:
    """O menor PNG valido."""
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


def make_minimal_wav() -> bytes:
    """O menor WAV valido."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<100h", *([0] * 100)))
    return buf.getvalue()


class FakeVisionLlm(BaseChatModel):
    """Modelo de mentira: confere se a foto chegou e devolve um JSON."""

    saw_image_data_uri: bool = False

    @property
    def _llm_type(self) -> str:
        return "fake-vision-llm"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        for msg in messages:
            if isinstance(msg.content, list):
                for part in msg.content:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        url = str(part.get("image_url", {}).get("url", ""))
                        if url.startswith("data:image/png;base64,"):
                            self.saw_image_data_uri = True

        payload = {
            "summary": "Cafeteira elétrica de bancada com acabamento em aço inox e detalhes pretos.",
            "product_category": "Cozinha & Utilidades",
            "visual_features": ["jarra inox", "base aquecedora", "acabamento moderno"],
            "colors": ["prata", "preto"],
            "materials": ["aço inox", "polipropileno"],
            "detected_keywords": "Cafeteira",
        }
        return ChatResult(
            generations=[
                ChatGeneration(message=AIMessage(content=json.dumps(payload, ensure_ascii=False)))
            ]
        )


class StubVisionProvider:
    provider_name = "stub_gemini_vision"

    def analyze_image(
        self,
        *,
        image_bytes: bytes,
        mime_type: str,
        user_caption: str | None = None,
    ) -> VisionAnalysisResult:
        return VisionAnalysisResult(
            summary="Headphone over-ear sem fio preto com almofadas acolchoadas.",
            product_category="Eletrônicos & Acessórios",
            visual_features=["over-ear", "bluetooth", "acabamento fosco"],
            colors=["preto"],
            materials=["polímero", "couro sintético"],
            detected_keywords="Fone",
            provider=self.provider_name,
            is_live_ai=True,
        )


class StubSpeechToTextProvider:
    """Provider-agnostic stub STT provider returning a realistic Portuguese transcript."""

    provider_name = "stub_gemini_stt"

    def transcribe(
        self,
        *,
        audio_bytes: bytes,
        mime_type: str,
        language: str = "pt-BR",
        transcript_hint: str | None = None,
    ) -> TranscriptionResult:
        return TranscriptionResult(
            transcript=transcript_hint
            or "Qual o horário de funcionamento e endereço da loja?",
            language=language,
            provider=self.provider_name,
            is_live_ai=True,
        )


@pytest.fixture()
def multimodal_client(test_app: FastAPI) -> TestClient:
    rag_service = RagService(
        settings=test_app.state.settings,
        embeddings=DeterministicTokenEmbeddings(),
    )
    chat_service = ChatService(
        settings=test_app.state.settings,
        rag_service=rag_service,
        use_configured_llm=False,
    )
    mm_service = MultimodalService(
        settings=test_app.state.settings,
        chat_service=chat_service,
        vision_provider=StubVisionProvider(),
        stt_provider=StubSpeechToTextProvider(),
    )
    test_app.state.rag_service = rag_service
    test_app.state.chat_service = chat_service
    test_app.state.multimodal_service = mm_service

    with TestClient(test_app) as client:
        with test_app.state.db_manager.session_factory() as session:
            seed_database(session, settings=test_app.state.settings)
        yield client


class TestMultimodalCapabilitiesAndValidation:
    """Arquivo que nao e foto nem audio de verdade e recusado."""

    def test_model_capability_matrix(self) -> None:
        flash_caps = get_model_capabilities("gemini-2.5-flash")
        assert flash_caps.supports_text is True
        assert flash_caps.supports_image_input is True
        assert flash_caps.supports_audio_input is True

        emb_caps = get_model_capabilities("models/gemini-embedding-001")
        assert emb_caps.supports_image_input is False
        assert emb_caps.supports_audio_input is False

    def test_image_and_audio_magic_byte_validation(self) -> None:
        assert validate_image_upload(
            filename="foto.png", content=make_minimal_png(), max_size_bytes=1024 * 1024
        ) == "image/png"
        assert validate_audio_upload(
            filename="voz.wav", content=make_minimal_wav(), max_size_bytes=1024 * 1024
        ) == "audio/wav"
        assert validate_audio_upload(
            filename="mensagem_voz.webm",
            content=b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01",
            max_size_bytes=1024 * 1024,
        ) == "audio/webm"
        assert validate_audio_upload(
            filename="mensagem_voz.ogg",
            content=b"OggS\x00\x02\x00\x00\x00\x00\x00\x00",
            max_size_bytes=1024 * 1024,
        ) == "audio/ogg"
        assert validate_audio_upload(
            filename="mensagem_voz.m4a",
            content=b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00",
            max_size_bytes=1024 * 1024,
        ) == "audio/mp4"
        assert validate_audio_upload(
            filename="mensagem_voz.mp4",
            content=b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00",
            max_size_bytes=1024 * 1024,
        ) == "audio/mp4"

        # Disallowed extension
        with pytest.raises(DomainValidationError):
            validate_image_upload(filename="malware.exe", content=b"MZ123", max_size_bytes=1024)
        with pytest.raises(DomainValidationError):
            validate_audio_upload(filename="documento.txt", content=b"texto livre", max_size_bytes=1024)

        # Fake PNG header
        with pytest.raises(DomainValidationError):
            validate_image_upload(filename="fake.png", content=b"not-a-png", max_size_bytes=1024)

        # Fake WAV / WEBM header (arbitrary file renamed as audio)
        with pytest.raises(DomainValidationError):
            validate_audio_upload(filename="fake.wav", content=b"not-a-wav", max_size_bytes=1024)
        with pytest.raises(DomainValidationError):
            validate_audio_upload(
                filename="spoofed.webm", content=b"%PDF-1.4 fake pdf bytes", max_size_bytes=1024
            )

    def test_gemini_vision_provider_encodes_image_and_parses_structured_json(self) -> None:
        fake_llm = FakeVisionLlm()
        provider = GeminiVisionProvider(
            settings=Settings(app_env="testing", gemini_llm_model="gemini-2.5-flash"),
            llm=fake_llm,
        )
        result = provider.analyze_image(
            image_bytes=make_minimal_png(),
            mime_type="image/png",
            user_caption="Vocês têm essa cafeteira?",
        )
        assert fake_llm.saw_image_data_uri is True
        assert result.is_live_ai is True
        assert result.detected_keywords == "Cafeteira"
        assert "aço inox" in result.materials

    def test_offline_stt_never_fabricates_transcript_without_hint(self) -> None:
        provider = FallbackSpeechToTextProvider()
        with pytest.raises(ConfigurationError):
            provider.transcribe(audio_bytes=make_minimal_wav(), mime_type="audio/wav")

        hint_res = provider.transcribe(
            audio_bytes=make_minimal_wav(),
            mime_type="audio/wav",
            transcript_hint="Quero ver a cafeteira inox",
        )
        assert hint_res.is_live_ai is False
        assert hint_res.transcript == "Quero ver a cafeteira inox"


class TestMultimodalApiEndToEnd:
    """Foto e audio chegam aos agentes, e a resposta volta so em texto."""

    def test_capabilities_endpoint(self, multimodal_client: TestClient) -> None:
        resp = multimodal_client.get("/api/v1/multimodal/capabilities")
        assert resp.status_code == 200
        data = resp.json()
        assert data["supports_image_input"] is True
        assert data["supports_audio_input"] is True
        assert data["active_vision_provider"] == "stub_gemini_vision"
        assert data["active_stt_provider"] == "stub_gemini_stt"

    def test_image_upload_routes_to_product_agent_and_matches_catalog(
        self, multimodal_client: TestClient
    ) -> None:
        resp = multimodal_client.post(
            "/api/v1/chat/image",
            files={"file": ("headphone.png", make_minimal_png(), "image/png")},
            data={"caption": "Vocês têm algum fone parecido com esse?"},
        )
        assert resp.status_code == 200
        body = resp.json()

        assert body["vision_analysis"]["detected_keywords"] == "Fone"
        assert body["chat"]["agent_trace"] == ["orchestrator", "product"]
        assert "Fone de Ouvido Sem Fio" in body["chat"]["response"]
        assert "audio_response" not in body

    def test_invalid_image_upload_returns_422(self, multimodal_client: TestClient) -> None:
        resp = multimodal_client.post(
            "/api/v1/chat/image",
            files={"file": ("spoofed.png", b"plain text not png", "image/png")},
        )
        assert resp.status_code == 422

    def test_audio_upload_transcribes_and_is_answered_in_text(
        self, multimodal_client: TestClient
    ) -> None:
        resp = multimodal_client.post(
            "/api/v1/chat/audio",
            files={"file": ("duvida.wav", make_minimal_wav(), "audio/wav")},
        )
        assert resp.status_code == 200
        body = resp.json()

        assert "endereço da loja" in body["transcription"]["transcript"]
        assert body["chat"]["agent_trace"] == ["orchestrator", "operation_info"]
        assert "Endereço" in body["chat"]["response"]

        assert "audio_response" not in body

    def test_a_new_file_clears_the_old_ones(self, multimodal_client: TestClient, monkeypatch) -> None:
        """A foto do cliente nao fica guardada para sempre, mesmo sem o worker."""
        monkeypatch.setattr("app.services.multimodal_service._LAST_PRUNE_MONO", float("-inf"))
        uploads = multimodal_client.app.state.settings.resolved_uploads_dir
        uploads.mkdir(parents=True, exist_ok=True)
        old = uploads / "img_antiga.png"
        old.write_bytes(make_minimal_png())
        two_days_ago = time.time() - 2 * 86400
        os.utime(old, (two_days_ago, two_days_ago))
        sent = multimodal_client.post(
            "/api/v1/chat/image", files={"file": ("nova.png", make_minimal_png(), "image/png")}
        )
        assert sent.status_code == 200
        assert not old.exists() and len(list(uploads.glob("img_*"))) == 1

    def test_microphone_webm_recording_returns_text_reply(
        self, multimodal_client: TestClient
    ) -> None:
        webm_bytes = b"\x1a\x45\xdf\xa3" + (b"\x00" * 256)
        resp = multimodal_client.post(
            "/api/v1/chat/audio",
            files={"file": ("mensagem_voz.webm", webm_bytes, "audio/webm")},
            data={
                "transcript_hint": "Quanto custa a Cafeteira Italiana AX-001?",
            },
        )
        assert resp.status_code == 200
        body = resp.json()

        assert body["transcription"]["transcript"] == "Quanto custa a Cafeteira Italiana AX-001?"
        assert body["chat"]["agent_trace"] == ["orchestrator", "sales"]
        assert "Cafeteira Italiana" in body["chat"]["response"]
        assert "audio_response" not in body
