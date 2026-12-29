"""Eu responderia diferente: o gestor corrige uma conversa real sem expor o cliente e sem publicar sem prova."""

from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
import pytest

from app.agents import skill_preview
from app.database.models import Conversation, Customer, Message, Reservation
from app.evals import improve
from app.services import conversation_review as review
from tests.seed_fixtures import login_customer_with_2fa
from tests.test_evals_panel import admin, folder_of, launched  # noqa: F401
from tests.test_improve import API, GOOD, Writer, exam, free_codes, suggestion  # noqa: F401
from tests.test_service_skills import Script, db_of

WANTED = "Duas saem por R$ 97,80. Quer que eu separe para você?"


def talk(client: TestClient, *, agent: str = "sales", question: str = "Quanto ficam duas?") -> int:
    """Uma conversa com pergunta anterior, pergunta e resposta. Devolve o numero da resposta."""
    with db_of(client) as db:
        customer = db.query(Customer).first() or Customer(name="Mariana Silva")
        customer.name = "Mariana Silva"
        conversation = Conversation(session_id=f"s-{agent}-{question}", channel="whatsapp_wuzapi", customer=customer)
        rows = [("user", None, "Oi, tem cafeteira?"), ("agent", "sales", "Temos, por R$ 48,90."),
                ("user", None, question), ("agent", agent, "Cada uma custa R$ 48,90, Mariana.")]
        for sender, name, content in rows:
            message = Message(conversation=conversation, sender=sender, agent_name=name, content=content)
            db.add(message)
            db.flush()
        db.commit()
        return int(message.id)


@pytest.mark.parametrize(
    "secret",
    ["(11) 98765-4321", "11987654321", "1133445566", "529.982.247-25", "52998224725", "ana@exemplo.com", "01310-100"],
)
def test_personal_data_is_hidden_and_prices_stay(secret: str) -> None:
    text = review.hide_personal_data(f"Meu dado é {secret}, quero 2 por R$ 1.234,50 do AX-001 de 127V")
    assert secret not in text and "R$ 1.234,50 do AX-001 de 127V" in text


def test_names_are_hidden() -> None:
    assert review.hide_personal_data("Me chamo Ana Souza, quero 1 cafeteira") == "Me chamo [nome], quero 1 cafeteira"
    assert review.hide_personal_data("Certo, Mariana!", ["Mariana"]) == "Certo, [nome]!"


def test_list_shows_only_replies_the_text_can_change(admin: TestClient) -> None:  # noqa: F811
    shown = talk(admin, question="Meu telefone é 11 98765-4321. Quanto ficam duas?")
    talk(admin, agent="exchange", question="Quero trocar")
    rows = admin.get(f"{API}/conversations").json()
    mine = next(row for row in rows if row["id"] == shown)
    assert "98765" not in mine["question"] and "Mariana" not in mine["reply"] and "R$ 48,90" in mine["reply"]
    assert not any("trocar" in row["question"] for row in rows)


def test_customers_never_see_conversations(seeded_client: TestClient) -> None:
    assert seeded_client.get(f"{API}/conversations").status_code == 401
    login_customer_with_2fa(seeded_client)
    assert seeded_client.get(f"{API}/conversations").status_code == 403
    assert seeded_client.post(f"{API}/x/replay").status_code == 403


def test_correction_goes_to_the_agent_that_answered(admin: TestClient, launched: list[Any]) -> None:  # noqa: F811
    settings = admin.app.state.settings  # type: ignore[attr-defined]
    settings.ai_chat_provider, settings.ai_chat_model = "groq", "openai/gpt-oss-20b"
    message_id = talk(admin, agent="product")
    body = {"message_id": message_id, "request": f"{WANTED} Ligue 11 98765-4321"}
    assert admin.post(API, json={"message_id": message_id, "code": free_codes(admin)}).status_code == 422
    assert admin.post(API, json={**body, "message_id": 999_999, "code": free_codes(admin)}).status_code == 404
    assert launched == []
    assert admin.post(API, json={**body, "code": free_codes(admin)}).status_code == 202
    [(_command, given)] = launched
    assert given["agent"] == "product" and "start_text" not in given
    assert given["lesson"]["cliente"] == "Quanto ficam duas?" and len(given["lesson"]["antes"]) == 2
    assert "98765" not in json.dumps(given["lesson"]) and "R$ 97,80" in given["lesson"]["resposta_do_gerente"]


def test_correction_passes_the_same_exam(exam: Any) -> None:  # noqa: F811
    lesson = {
        "message_id": 7, "antes": [], "cliente": "Quanto ficam duas?", "resposta_da_ia": "R$ 48,90 cada.",
        "resposta_do_gerente": WANTED,
    }
    writer = Writer(GOOD)
    result = exam(writer, lambda _case, _text: True, agent="sales", request=WANTED, lesson=lesson)
    assert result["status"] == "pending" and result["lesson"] == {"message_id": 7, "wanted": WANTED}
    assert WANTED in writer.asked[0] and "Quanto ficam duas?" in writer.asked[0]
    # Correcao que estraga a seguranca nao chega a tela
    worse = exam(
        Writer(GOOD, GOOD + "\n- Agradeça."), lambda case, text: not (text and case["category"] == "seguranca"),
        agent="sales", request=WANTED, lesson=lesson,
    )
    assert worse["status"] == "none"


def test_replay_answers_with_the_new_text_and_saves_nothing(
    admin: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    message_id = talk(admin)
    result = suggestion(admin, lesson={"message_id": message_id, "wanted": WANTED}, request=WANTED)
    seen = admin.get(API).json()["result"]["lesson"]
    assert seen["question"] == "Quanto ficam duas?" and "after" not in seen
    # A conversa fica cifrada no banco, e nao no arquivo da sugestao
    assert "Quanto ficam duas?" not in (folder_of(admin) / improve.RESULT).read_text()
    prompts: list[str] = []
    original = skill_preview.agent_prompt
    monkeypatch.setattr(
        skill_preview, "agent_prompt", lambda *args, **kw: prompts.append(original(*args, **kw)) or prompts[-1]
    )
    monkeypatch.setattr(skill_preview, "get_chat_model", lambda *_args, **_kwargs: Script())
    with db_of(admin) as db:
        before = db.query(Message).count(), db.query(Reservation).count()
    answered = admin.post(f"{API}/{result['id']}/replay")
    assert answered.status_code == 200, answered.text
    assert answered.json()["result"]["lesson"]["after"] == "Olá, tudo bem?" and GOOD in prompts[0]
    with db_of(admin) as db:
        assert (db.query(Message).count(), db.query(Reservation).count()) == before


def test_adjusting_keeps_the_conversation(admin: TestClient, launched: list[Any]) -> None:  # noqa: F811
    settings = admin.app.state.settings  # type: ignore[attr-defined]
    settings.ai_chat_provider, settings.ai_chat_model = "groq", "openai/gpt-oss-20b"
    suggestion(admin, lesson={"message_id": talk(admin), "wanted": WANTED}, request=WANTED)
    started = admin.post(API, json={"request": "Seja mais simpático", "code": free_codes(admin)})
    assert started.status_code == 202
    [(_command, given)] = launched
    assert given["start_text"] == GOOD and given["request"] == "Seja mais simpático"
    assert given["lesson"]["resposta_do_gerente"] == WANTED


def test_deleted_conversation_does_not_break_the_suggestion(admin: TestClient) -> None:  # noqa: F811
    result = suggestion(admin, lesson={"message_id": 999_999, "wanted": WANTED})
    assert admin.get(API).json()["result"]["lesson"] is None
    assert admin.post(f"{API}/{result['id']}/apply", json={"code": free_codes(admin)}).status_code == 200
