"""API oficial: audio, foto, tempo de leitura, tempo de resposta e "digitando...", com uma Meta simulada."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from app.core.channels.whatsapp_cloud import parse_meta_whatsapp_payload
from app.database.base import utc_now
from app.database.models import AppSetting, AuditLog, HumanHandoff, Message, PendingInboundMessage
from app.exceptions import ExternalServiceError
from app.multimodal.vision import VisionAnalysisResult
from app.services import inbound_message_queue as queue
from app.services import whatsapp_conversation as talk
from app.services.panel_settings_service import set_panel_setting
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_whatsapp_cloud import APP_SECRET, CLIENT, HOOK, NUMBER, URL, connect

OGG, JPG = b"OggS" + b"\0" * 40, b"\xff\xd8\xff" + b"\0" * 40
CHOICE = {"read_image": False, "read_audio": True, "typing": False, "read_wait": 45, "reply_wait": 5}


def _opus(seconds: int) -> bytes:
    """Gravacao de voz com a duracao escrita na ultima pagina, como o WhatsApp manda."""
    page = b"OggS\0\0" + (seconds * 48_000).to_bytes(8, "little") + b"\0" * 14
    return b"OggS" + b"\0" * 24 + b"OpusHead" + b"\0" * 20 + page


class Meta:
    """A loja com a API oficial ligada e IA de foto e de audio de mentira."""

    def __init__(self, store: Store) -> None:  # noqa: F811
        self.store, self.app = store, store.client.app
        self.sent: list[str] = []
        self.typing: list[dict[str, Any]] = []
        self.downloads: list[str] = []
        self.asked: list[Any] = []
        self.heard: str | None = "Tem cafeteira?"
        self.file = {"audio-1": (OGG, "audio/ogg"), "foto-1": (JPG, "image/jpeg")}
        self.size = 44
        state = self.app.state
        state.chat_service._use_configured_llm = False
        state.meta_whatsapp_transport = httpx.MockTransport(self._graph)
        seen = VisionAnalysisResult(
            summary="Cafeteira preta", product_category="cozinha", visual_features=[], colors=[], materials=[],
            detected_keywords="cafeteira", image_kind="product", provider="teste", is_live_ai=True,
        )
        media = state.multimodal_service
        media._stt_override = SimpleNamespace(provider_name="teste", transcribe=self._transcribe)
        media._vision_override = SimpleNamespace(provider_name="teste", analyze_image=lambda **_: seen)
        real = state.chat_service.process_message

        def process(db: Any, *, envelope: Any, **kwargs: Any) -> Any:
            self.asked.append(envelope)
            return real(db, envelope=envelope, **kwargs)

        state.chat_service.process_message = process
        login_admin_with_2fa(store.client)
        assert connect(store).status_code == 200

    def _transcribe(self, **_: Any) -> Any:
        if self.heard is None:
            raise ExternalServiceError("fora do ar")
        return SimpleNamespace(transcript=self.heard, provider="teste", is_live_ai=True)

    def _graph(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "lookaside.fbsbx.com":
            self.downloads.append(path.strip("/"))
            return httpx.Response(200, content=self.file[path.strip("/")][0])
        if path.endswith("/phone_numbers"):
            return httpx.Response(200, json={"data": [{"id": NUMBER}]})
        if path.endswith("/subscribed_apps"):
            return httpx.Response(200, json={"success": True})
        if request.method == "GET":
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={
                "url": f"https://lookaside.fbsbx.com/{name}", "mime_type": self.file[name][1], "file_size": str(self.size),
            })
        body = json.loads(request.content)
        if body.get("status") == "read":
            self.typing.append(body)
            return httpx.Response(200, json={"success": True})
        self.sent.append(body["text"]["body"])
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out{len(self.sent)}"}]})

    def options(self, **changes: Any) -> None:
        with self.store.db() as db:
            talk.save_cloud_conversation_options(db, options={**talk.DEFAULTS, **changes}, actor=None)

    @property
    def waiting(self) -> int:
        with self.store.db() as db:
            return db.scalar(select(func.count(PendingInboundMessage.id))) or 0

    def chat(self, *messages: dict[str, Any], gap: float = 0.0, before: Callable[[], None] | None = None) -> list[dict]:
        """Manda pelo webhook assinado e espera a loja terminar."""

        async def run() -> list[dict]:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                answers = []
                for message in messages:
                    raw = _event(message)
                    signature = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
                    sent = await client.post(HOOK, content=raw, headers={"X-Hub-Signature-256": signature})
                    assert sent.status_code == 200
                    answers.append(sent.json())
                    await asyncio.sleep(gap)
                if before:
                    before()
                with self.store.db() as db:
                    tasks = list(queue._queue_for(db).resuming.values())
                await asyncio.wait_for(asyncio.gather(*tasks), 20)
                return answers

        return asyncio.run(run())


def _event(*messages: dict[str, Any]) -> bytes:
    value = {"metadata": {"phone_number_id": NUMBER}, "messages": list(messages)}
    return json.dumps({"entry": [{"changes": [{"value": value}]}]}).encode()


def _message(kind: str, content: dict[str, Any], message_id: str, **sender: str) -> dict[str, Any]:
    return {"id": message_id, "type": kind, kind: content, **(sender or {"from": CLIENT})}


def _text(body: str, message_id: str = "wamid.t1", **sender: str) -> dict[str, Any]:
    return _message("text", {"body": body}, message_id, **sender)


def _audio(message_id: str = "wamid.a1", mime: str = "audio/ogg; codecs=opus") -> dict[str, Any]:
    return _message("audio", {"id": "audio-1", "mime_type": mime, "voice": True}, message_id)


def _photo(caption: str = "", message_id: str = "wamid.f1") -> dict[str, Any]:
    return _message("image", {"id": "foto-1", "mime_type": "image/jpeg", "caption": caption}, message_id)


@pytest.fixture
def meta(store: Store) -> Meta:  # noqa: F811
    return Meta(store)


# --- Audio e foto ---


def test_voice_message_is_answered(meta: Meta) -> None:
    result = meta.chat(_audio())[0]
    assert result["processed_count"] == 1 and result["results"][0]["reply_sent_via_meta"] is True
    assert meta.asked[0].text == "Tem cafeteira?" and meta.asked[0].modality == "audio"
    assert meta.downloads == ["audio-1"] and len(meta.sent) == 1


@pytest.mark.parametrize("caption, asked", [("Quanto custa essa?", "Quanto custa essa?"), ("", "cafeteira")])
def test_photo_reaches_the_ai_with_what_was_seen(meta: Meta, caption: str, asked: str) -> None:
    meta.chat(_photo(caption))
    envelope = meta.asked[0]
    assert asked in envelope.text and envelope.modality == "image" and envelope.media_bytes == JPG
    assert envelope.media_context["summary"] == "Cafeteira preta" and len(meta.sent) == 1


@pytest.mark.parametrize("message, option", [(_audio(), "read_audio"), (_photo(), "read_image")])
def test_turned_off_does_not_download_and_asks_to_write(meta: Meta, message: dict[str, Any], option: str) -> None:
    meta.options(**{option: False})
    meta.chat(message)
    assert not meta.downloads and len(meta.sent) == 1 and "Não consegui" in meta.sent[0]


def test_strange_or_big_file_is_not_downloaded(meta: Meta) -> None:
    meta.chat(_audio(mime="audio/amr"))
    meta.size = 10**9
    meta.chat(_audio("wamid.a2"))
    assert not meta.downloads and len(meta.sent) == 2 and all("ouvir seu áudio" in reply for reply in meta.sent)


@pytest.mark.parametrize("seconds, understood", [(299, True), (301, False)])
def test_long_recording_is_not_transcribed(meta: Meta, seconds: int, understood: bool) -> None:
    meta.file["audio-1"] = (_opus(seconds), "audio/ogg")
    meta.chat(_audio())
    assert (meta.asked[0].text == "Tem cafeteira?") is understood
    assert ("ouvir seu áudio" in meta.sent[0]) is not understood


def test_transcription_down_asks_to_write(meta: Meta) -> None:
    meta.heard = None
    meta.chat(_audio())
    assert "ouvir seu áudio" in meta.sent[0] and meta.waiting == 0


def test_nothing_is_read_while_the_team_is_answering(meta: Meta) -> None:
    meta.chat(_text("Quero falar com atendente"))
    with meta.store.db() as db:
        assert db.scalar(select(func.count(HumanHandoff.id))) == 1
    sent = len(meta.sent)
    meta.options(typing=True)
    meta.chat(_audio())
    assert not meta.downloads and not meta.typing and len(meta.sent) == sent


def test_audio_without_file_is_ignored() -> None:
    event = json.loads(_event(_message("audio", {}, "wamid.x")))
    assert parse_meta_whatsapp_payload(event) == []


# --- Tempo de leitura ---


def test_broken_messages_become_one_answer(meta: Meta) -> None:
    meta.options(read_wait=1)
    answers = meta.chat(_text("Oi"), _audio(), _text("na cor preta", "wamid.t2"), gap=0.2)
    assert [answer["status"] for answer in answers] == ["queued"] * 3
    assert [envelope.text for envelope in meta.asked] == ["Oi\nTem cafeteira?\nna cor preta"]
    assert len(meta.sent) == 1 and meta.waiting == 0
    with meta.store.db() as db:
        assert db.scalar(select(func.count(Message.id)).where(Message.sender == "user")) == 1


def test_resent_event_does_not_answer_twice(meta: Meta) -> None:
    meta.options(read_wait=1)
    meta.chat(_text("Oi"), _text("Oi"))
    assert meta.chat(_text("Oi"))[0]["status"] == "duplicate_ignored"
    assert len(meta.asked) == 1 and len(meta.sent) == 1


def test_customers_are_not_mixed_nor_the_one_without_phone(meta: Meta) -> None:
    meta.options(read_wait=1)
    meta.chat(_text("Oi"), _text("Segredo", "wamid.t2", from_user_id="BR.13491208655302741918"))
    assert sorted(envelope.text for envelope in meta.asked) == ["Oi", "Segredo"] and len(meta.sent) == 2


def test_channel_turned_off_during_the_wait_answers_nobody(meta: Meta) -> None:
    meta.options(read_wait=1)

    def off() -> None:
        with meta.store.db() as db:
            set_panel_setting(db, "whatsapp_cloud", {"enabled": False}, actor=None)
            db.commit()

    meta.chat(_text("Oi"), before=off)
    assert not meta.sent and not meta.asked and meta.waiting == 0


def test_each_connection_has_its_own_options(meta: Meta) -> None:
    meta.options(read_wait=30, read_audio=False)
    with meta.store.db() as db:
        assert talk.conversation_options(db) == talk.DEFAULTS
        assert talk.conversation_options(db, "meta_whatsapp")["read_wait"] == 30


# --- Tempo de resposta e "digitando" ---


def test_reply_waits_saved_and_typing_shows(meta: Meta, monkeypatch: pytest.MonkeyPatch) -> None:
    meta.options(reply_wait=3, typing=True)
    held: list[bool] = []
    hold = queue._hold

    def spy(db: Any, row: PendingInboundMessage, seconds: float) -> Any:
        result = hold(db, row, min(seconds, 0.3))
        with meta.store.db() as other:
            held.append(bool(other.scalars(select(PendingInboundMessage)).one().reply) and not meta.sent)
        return result

    monkeypatch.setattr(queue, "_hold", spy)
    assert meta.chat(_text("Tem cafeteira?"))[0]["status"] == "queued"
    assert held == [True] and len(meta.asked) == 1 and len(meta.sent) == 1 and meta.waiting == 0
    # Uma vez so: na API oficial ele dura 25 s e some com a resposta
    assert meta.typing == [{
        "messaging_product": "whatsapp", "status": "read", "message_id": "wamid.t1", "typing_indicator": {"type": "text"},
    }]


def test_crash_while_waiting_still_gives_one_answer(meta: Meta) -> None:
    meta.options(read_wait=30)
    with meta.store.db() as db:
        for number, body in enumerate(("Oi", "Tem cafeteira?")):
            message = parse_meta_whatsapp_payload(json.loads(_event(_text(body, f"wamid.q{number}"))))[0]
            assert queue.accept_message(db, message, b"{}")
        db.execute(update(PendingInboundMessage).values(next_try_at=utc_now() - timedelta(seconds=1)))
        db.commit()

    async def resume() -> None:
        await asyncio.gather(*await queue.resume_waiting_messages(meta.app))

    asyncio.run(resume())
    assert [envelope.text for envelope in meta.asked] == ["Oi\nTem cafeteira?"] and len(meta.sent) == 1


# --- Painel ---


def test_panel_saves_only_the_offered_times(meta: Meta) -> None:
    client = meta.store.client
    assert client.get(URL).json()["conversation"] == talk.DEFAULTS
    assert client.put(f"{URL}/conversation", json={**CHOICE, "read_wait": 7}).status_code == 422
    assert client.put(f"{URL}/conversation", json=CHOICE).json()["conversation"] == CHOICE
    with meta.store.db() as db:
        log = db.scalars(select(AuditLog).where(AuditLog.action == "whatsapp_cloud.conversation_changed")).one()
        assert log.actor_user_id and db.get(AppSetting, "whatsapp_conversation") is None


def test_panel_shows_the_same_fields_in_both_connections(meta: Meta) -> None:
    page = meta.store.client.get("/admin").text
    for name in ("read-image", "read-audio", "typing", "read-wait", "reply-wait"):
        assert page.count(f'id="wuzapi-{name}"') == page.count(f'id="wa-cloud-{name}"') == 1
