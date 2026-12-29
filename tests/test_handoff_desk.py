"""Atendimento humano dentro do sistema: aviso sem o telefone do cliente, codigo, assumir, responder e encerrar."""

from __future__ import annotations

import re
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models import FakeListChatModel
from sqlalchemy import select

from app.agents.chat_channels import ChannelEnvelope
from app.agents.chat_service import ChatService
from app.agents.human_handoff import make_human_handoff_node
from app.agents.orchestrator import classify_intent_deterministic
from app.agents.state import AgentRuntime
from app.database.base import utc_now
from app.database.models import AuditLog, Conversation, HumanHandoff, Message, NotificationDispatchLog, NotificationRecipient
from app.logging_config import redact_sensitive_text
from app.services import handoff_desk as desk
from app.services import opening_hours
from app.services.opening_summary import send_opening_summaries
from app.services.staff_notifications import split_link_button
from app.tools.registry import ToolContext
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401
from tests.test_post_purchase import SALES, WhatsApp, whatsapp  # noqa: F401

ANA, BIA = "5511911112222", "5511933334444"
CLIENT = "5511966664444"
SITE = "https://loja.teste"


class Desk:
    """Dois colaboradores com o celular de cada um, e um cliente no WhatsApp."""

    def __init__(self, store: Store, whats: WhatsApp) -> None:  # noqa: F811
        self.store, self.whats = store, whats
        store.settings.public_base_url = SITE
        whats.connect()
        for phone, name in ((ANA, "Ana"), (BIA, "Bia")):
            whats.recipient("human_handoff", phone)
            self.person(phone, recipient_name=name)
        self.phones = {phone: TestClient(store.client.app) for phone in (ANA, BIA)}

    @property
    def chat(self) -> ChatService:
        return self.store.client.app.state.chat_service

    def person(self, phone: str, **values: object) -> None:
        with self.store.db() as db:
            row = db.scalar(select(NotificationRecipient).where(NotificationRecipient.whatsapp_phone == phone))
            for key, value in values.items():
                setattr(row, key, value)
            db.commit()

    def says(self, text: str, *, site: bool = False) -> str:
        with self.store.db() as db:
            envelope = (
                ChannelEnvelope(text=text, session_id="wa-cliente-do-site-1")
                if site
                else ChannelEnvelope(
                    text=text, session_id=f"wuzapi_{CLIENT}", channel="whatsapp_wuzapi",
                    sender_phone_e164=f"+{CLIENT}", sender_external_id=CLIENT,
                )
            )
            return self.chat.process_message(db, envelope=envelope, wuzapi_transport=self.whats.transport).response

    def link(self, phone: str = ANA) -> str:
        return re.findall(rf"{SITE}(/equipe/atendimento/\S+)", "\n".join(self.whats.to(phone)))[-1]

    def enter(self, phone: str = ANA) -> str:
        url = self.link(phone)
        self.phones[phone].post(f"{url}/codigo")
        code = re.findall(r"código é \*(\d{3} \d{3})\*", "\n".join(self.whats.to(phone)))[-1]
        self.phones[phone].post(f"{url}/entrar", data={"code": code})
        return url

    def take(self, phone: str = ANA) -> str:
        url = self.enter(phone)
        self.phones[phone].post(f"{url}/assumir")
        return url

    def answer(self, url: str, text: str, phone: str = ANA) -> httpx.Response:
        return self.phones[phone].post(f"{url}/responder", data={"text": text})

    def handoff(self) -> HumanHandoff:
        with self.store.db() as db:
            return db.scalar(select(HumanHandoff).order_by(HumanHandoff.id.desc()))

    def change(self, **values: object) -> None:
        with self.store.db() as db:
            row = db.scalar(select(HumanHandoff).order_by(HumanHandoff.id.desc()))
            for key, value in values.items():
                setattr(row, key, value)
            db.commit()


@pytest.fixture
def team(store: Store, whatsapp: WhatsApp) -> Desk:  # noqa: F811
    return Desk(store, whatsapp)


def test_the_notice_never_carries_the_customer_phone(team: Desk) -> None:
    team.says("meu telefone é 11 98888-7777 e meu e-mail é eu@casa.com")
    team.says("Quero falar com um atendente, meu CPF é 123.456.789-09")
    [notice] = team.whats.to(ANA)
    assert "ATENDIMENTO HUMANO" in notice and "Resumo:" in notice and "atendente" in notice
    for private in (CLIENT, "98888-7777", "eu@casa.com", "123.456.789-09"):
        assert private not in notice
    # Cada pessoa tem o proprio link
    assert team.link(ANA) != team.link(BIA)


def test_the_link_becomes_a_button(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    text, url, label = split_link_button(team.whats.to(ANA)[0])
    assert label == "Abrir atendimento" and url.startswith(f"{SITE}/equipe/atendimento/") and SITE not in text


def test_without_a_public_address_it_says_to_use_the_store_phone(team: Desk) -> None:
    team.store.settings.public_base_url = None
    team.says("Quero falar com um atendente")
    [notice] = team.whats.to(ANA)
    assert "/equipe/" not in notice and CLIENT not in notice
    assert "Responda pelo celular da loja, na conversa com o número de final 4444" in notice


def test_from_the_code_to_the_end_of_the_conversation(team: Desk) -> None:
    team.says("Quanto custa a cafeteira italiana?")
    team.says("Quero falar com um atendente")
    url = team.link()
    locked = team.phones[ANA].get(url).text
    assert "Olá, Ana" in locked and "Enviar código" in locked and "Resumo" not in locked and "cafeteira" not in locked

    team.enter()
    offer = team.phones[ANA].get(url).text
    assert "Assumir atendimento" in offer and "cafeteira" in offer
    assert team.handoff().status == "pending"

    team.phones[ANA].post(f"{url}/assumir")
    taken = team.handoff()
    assert (taken.status, taken.assigned_to) == ("in_progress", "Ana")
    page = team.answer(url, "Oi, aqui é a Ana. Como posso ajudar?").text
    assert "Oi, aqui é a Ana" in page and CLIENT not in page
    assert team.whats.to(CLIENT) == ["Oi, aqui é a Ana. Como posso ajudar?"]
    # O que a IA tratou antes fica no resumo, e nao na conversa
    chat = page.split('id="team-chat"')[1]
    assert "Quanto custa a cafeteira" not in chat and "vou te passar para um atendente" not in chat

    # O cliente responde: a IA fica quieta, e a mensagem aparece na tela
    assert team.says("Minha cafeteira veio sem a tampa") == ""
    last = int(re.search(r'data-last="(\d+)"', page)[1])
    [fresh] = team.phones[ANA].get(f"{url}/mensagens?depois={last}").json()["messages"]
    assert (fresh["who"], fresh["text"]) == ("customer", "Minha cafeteira veio sem a tampa")

    assert "encerrado" in team.phones[ANA].post(f"{url}/encerrar").text
    assert team.handoff().status == "resolved"
    assert team.says("Bom dia") != ""
    assert team.phones[ANA].get(f"{url}/mensagens").status_code == 403
    with team.store.db() as db:
        actions = set(db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "human_handoff")))
        assert {"staff_link.opened", "handoff.taken", "handoff.finished"} <= actions


def test_only_one_person_takes_it(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    bia = team.enter(BIA)
    ana = team.take(ANA)
    assert "Outra pessoa assumiu" in team.phones[BIA].post(f"{bia}/assumir").text
    page = team.phones[BIA].get(bia).text
    assert "Ana está atendendo" in page and "Resumo" not in page
    team.answer(bia, "Respondendo por cima", BIA)
    assert team.phones[BIA].get(f"{bia}/mensagens").status_code == 403
    assert team.whats.to(CLIENT) == []

    # Ana saiu da equipe: o atendimento nao fica preso com ela
    team.person(ANA, is_active=False)
    assert team.phones[ANA].get(ana).status_code == 404
    team.phones[BIA].post(f"{bia}/assumir")
    assert team.handoff().assigned_to == "Bia"


def test_a_forwarded_link_is_useless(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    url = team.take()
    team.answer(url, "Oi")
    stranger = TestClient(team.store.client.app)
    assert "Enviar código" in stranger.get(url).text
    assert stranger.get(f"{url}/mensagens").status_code == 403
    stranger.post(f"{url}/responder", data={"text": "golpe"})
    stranger.post(f"{url}/encerrar")
    assert team.whats.to(CLIENT) == ["Oi"] and team.handoff().status == "in_progress"
    # A assinatura vale para um atendimento e uma pessoa
    number, token = url.split("/")[3:5]
    assert stranger.get(f"/equipe/atendimento/{int(number) + 1}/{token}").status_code == 404
    assert stranger.get(url[:-3] + "000").status_code == 404
    # O celular liberado para atender nao abre pedido nem painel
    assert team.phones[ANA].get("/api/v1/admin/handoffs").status_code == 401


def test_opening_the_link_changes_nothing(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    url, before = team.enter(), len(team.whats.sent)
    for suffix in ("", "/assumir", "/responder", "/encerrar", "/codigo"):
        team.phones[ANA].get(url + suffix)
    assert team.handoff().status == "pending" and len(team.whats.sent) == before


def test_taking_it_late_silences_the_ai_again(team: Desk) -> None:
    """O cliente pediu a noite: de manha a pausa ja venceu, mas quem assume e uma pessoa."""
    team.says("Quero falar com um atendente")
    team.change(created_at=utc_now() - timedelta(hours=14))
    team.take()
    assert team.says("oi, alguém aí?") == ""


def test_the_person_is_told_when_the_customer_answers_with_the_screen_closed(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    team.answer(team.take(), "Qual é o defeito?")
    heard = len(team.whats.to(ANA))
    team.says("não liga")
    # A tela estava aberta agora ha pouco
    assert len(team.whats.to(ANA)) == heard

    team.answer(team.link(), "Está na garantia?")
    team.change(seen_at=utc_now() - timedelta(minutes=5))
    others = len(team.whats.to(BIA))
    for text in ("sim", "comprei ontem", "tenho a nota"):
        team.says(text)
    [notice] = team.whats.to(ANA)[heard:]
    assert "CLIENTE RESPONDEU" in notice and "/equipe/atendimento/" in notice and CLIENT not in notice
    assert len(team.whats.to(BIA)) == others


def test_two_taps_send_one_message(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    url = team.take()
    team.answer(url, "Já verifico")
    team.answer(url, "Já verifico")
    assert team.whats.to(CLIENT) == ["Já verifico"]


def test_with_whatsapp_down_the_answer_waits_and_leaves_once(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    url = team.take()
    team.whats.online = False
    assert "vamos tentar de novo" in team.answer(url, "Um momento").text
    team.whats.online = True
    team.whats.retry()
    team.whats.retry()
    assert team.whats.to(CLIENT) == ["Um momento"]


@pytest.mark.parametrize("text", ["", "   ", "a" * 2001])
def test_empty_or_too_long_is_refused(team: Desk, text: str) -> None:
    team.says("Quero falar com um atendente")
    team.answer(team.take(), text)
    assert team.whats.to(CLIENT) == []


def test_closed_store_keeps_the_notice_until_it_opens(team: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opening_hours, "team_is_working", lambda *a, **k: False)
    team.says("Quero falar com um atendente")
    assert team.whats.to(ANA) == []
    monkeypatch.setattr(opening_hours, "team_is_working", lambda *a, **k: True)
    with team.store.db() as db:
        send_opening_summaries(db, team.store.settings, wuzapi_transport=team.whats.transport)
    team.whats.retry()
    [summary] = team.whats.to(ANA)
    assert "1 cliente esperando atendente" in summary and "/equipe/atendimento/" in summary and CLIENT not in summary
    team.take()
    assert team.handoff().assigned_to == "Ana"


def test_the_site_chat_receives_the_answer_without_the_name_of_who_wrote(team: Desk) -> None:
    team.says("Quero falar com um atendente", site=True)
    # Ninguem assumiu: no site a IA continua ajudando
    assert team.says("qual o horário de vocês?", site=True)
    url = team.take()
    assert "Enviar no chat do site" in team.phones[ANA].get(url).text
    team.answer(url, "Oi, sou da loja")
    assert team.says("oi!", site=True) == ""
    with team.store.db() as db:
        history = team.chat.get_session_history(db, session_id="wa-cliente-do-site-1")
    [mine] = [m for m in history.messages if m.sender == "human"]
    assert mine.content == "Oi, sou da loja" and mine.metadata_json == {}
    assert "Ana" not in history.model_dump_json()


def test_what_the_ai_answered_stays_out_of_both_chats(team: Desk) -> None:
    """No site a IA segue respondendo ate alguem assumir: isso nao e do atendimento humano."""
    team.says("Quero falar com um atendente", site=True)
    team.says("qual o horário de vocês?", site=True)
    url = team.take()
    team.answer(url, "Oi, sou da loja")
    team.says("minha entrega atrasou", site=True)
    team.says("alguém aí?", site=True)
    wanted = ["Quero falar com um atendente", "Oi, sou da loja", "minha entrega atrasou", "alguém aí?"]
    assert [m["text"] for m in team.phones[ANA].get(f"{url}/mensagens").json()["messages"]] == wanted
    login_admin_with_2fa(team.store.client)
    chat = team.store.client.get(f"/api/v1/admin/handoffs/{team.handoff().id}/chat").json()
    assert [m["text"] for m in chat["messages"]] == wanted and chat["summary"]


def test_the_admin_reads_answers_and_releases(team: Desk) -> None:
    team.says("Quero falar com um atendente")
    url = team.take()
    admin = team.store.client
    number = team.handoff().id
    base = f"/api/v1/admin/handoffs/{number}"
    assert TestClient(admin.app).get(f"{base}/chat").status_code == 401
    assert TestClient(admin.app).post(f"{base}/reply", json={"text": "oi"}).status_code == 401
    login_admin_with_2fa(admin)
    chat = admin.get(f"{base}/chat").json()
    assert (chat["customer_phone"], chat["assigned_to"], chat["blocked"]) == (CLIENT, "Ana", None)
    assert admin.post(f"{base}/reply", json={"text": "Aqui é o gerente"}).json() == {"outcome": "sent"}
    assert team.whats.to(CLIENT) == ["Aqui é o gerente"]
    assert "Aqui é o gerente" in team.phones[ANA].get(url).text

    admin.patch(base, json={"status": "pending"})
    assert (team.handoff().assigned_to, team.handoff().recipient_id) == (None, None)
    admin.patch(base, json={"status": "resolved"})
    assert admin.post(f"{base}/reply", json={"text": "tarde"}).status_code in {400, 422}
    assert "Atendimento encerrado" in team.phones[ANA].get(url).text


def test_official_whatsapp_only_takes_a_free_answer_for_24_hours(team: Desk) -> None:
    with team.store.db() as db:
        talk = Conversation(session_id=f"meta_{CLIENT}", channel="whatsapp_meta")
        db.add(talk)
        db.flush()
        db.add(Message(conversation_id=talk.id, sender="user", content="oi", created_at=utc_now() - timedelta(hours=25)))
        handoff = HumanHandoff(conversation_id=talk.id, reason="Pediu uma pessoa", context_summary="contexto")
        db.add(handoff)
        db.commit()
        assert "24 horas" in desk.why_not_reply(db, handoff)
        db.add(Message(conversation_id=talk.id, sender="user", content="alguém?"))
        db.commit()
        assert desk.why_not_reply(db, handoff) is None


def test_the_summary_comes_from_the_ai_and_never_blocks_the_call(team: Desk) -> None:
    state = {
        "session_id": "wa-1", "current_message": "quero uma pessoa", "channel": "web_whatsapp_sim",
        "messages": [{"sender": "user", "content": "a cafeteira veio sem tampa"}, {"sender": "agent", "content": "Entendi."}],
    }

    class Down(FakeListChatModel):
        def _call(self, *args: object, **kwargs: object) -> str:
            raise RuntimeError("fora do ar")

    with team.store.db() as db:
        for llm, expected in (
            (FakeListChatModel(responses=["Cafeteira sem a tampa. Ligue 11 98888-7777 ou veja https://golpe.com/x"]),
             "Cafeteira sem a tampa. Ligue (número oculto) ou veja (link removido)"),
            (Down(responses=["x"]), "a cafeteira veio sem tampa / quero uma pessoa"),
        ):
            ctx = ToolContext(db=db, rag_service=None, session_id="wa-1", settings=team.store.settings, wuzapi_transport=team.whats.transport)
            make_human_handoff_node(AgentRuntime(tool_ctx=ctx, llm=llm, strict_llm=True))(state)
            assert db.scalar(select(HumanHandoff.summary).order_by(HumanHandoff.id.desc())) == expected


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("Pedido AX-20261201-AB12 de R$ 1.249,90 para 10/03/2027", "Pedido AX-20261201-AB12 de R$ 1.249,90 para 10/03/2027"),
        ("liga no (11) 98888-7777", "liga no (número oculto)"),
        ("+55 11 98888 7777 ou 98888-7777", "(número oculto) ou (número oculto)"),
        ("cartão 4111 1111 1111 1111", "cartão (número oculto)"),
        (None, ""),
    ],
)
def test_what_may_go_to_a_personal_phone(raw: str | None, clean: str) -> None:
    assert desk.clean_summary(raw) == clean


def test_the_signature_stays_out_of_the_log_and_the_code_out_of_the_database(team: Desk) -> None:
    assert redact_sensitive_text("GET /equipe/atendimento/7/3-99-abc/mensagens") == "GET /equipe/atendimento/7/[REDACTED]/mensagens"
    team.says("Quero falar com um atendente")
    team.enter()
    code = re.findall(r"código é \*(\d{3} \d{3})\*", "\n".join(team.whats.to(ANA)))[-1]
    with team.store.db() as db:
        assert code not in "".join(row.message for row in db.scalars(select(NotificationDispatchLog)))


@pytest.mark.parametrize(
    ("text", "person"),
    [
        ("Quero falar com um atendente", True),
        ("quero falar com atendente", True),
        ("me passa pra uma pessoa", True),
        ("chama alguém aí", True),
        ("preciso conversar com um humano", True),
        ("quero um presente para uma pessoa especial", False),
        ("tem vaga de atendente?", False),
        ("quero uma cafeteira", False),
    ],
)
def test_asking_for_a_person_without_the_ai(text: str, person: bool) -> None:
    assert (classify_intent_deterministic(text)["assigned_agent"] == "human_handoff") is person


def test_a_sales_link_does_not_open_a_conversation(team: Desk) -> None:
    """A mesma assinatura de outro setor nao serve."""
    team.whats.recipient("sales_reservation", SALES)
    team.says("Quero falar com um atendente")
    with team.store.db() as db:
        seller = db.scalar(select(NotificationRecipient).where(NotificationRecipient.whatsapp_phone == SALES))
        url = desk.page_url(team.store.settings, seller, team.handoff().id)
    assert team.phones[ANA].get(url).status_code == 404
