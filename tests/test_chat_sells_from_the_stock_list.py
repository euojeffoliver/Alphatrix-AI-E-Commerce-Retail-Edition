"""A conversa inteira: nome uma vez, produto que so existe no PDF, quantidade, entrega e link no chat."""

from __future__ import annotations

from decimal import Decimal
import subprocess
import sys
from typing import Any

from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from sqlalchemy import select

from app.agents.buying import said_position, said_quantity, wants_to_buy
from app.agents.chat_service import ChatService
from app.agents.customer_name import told_name
from app.agents.orchestrator import ROUTE_TOOL
from app.agents.product_answer import no_fake_reservation
from app.agents.product_cards import one_per_line
from app.database.models import Product, Reservation
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, login_with_2fa
from tests.test_rag import rag_admin_client  # noqa: F401
from tests.test_stock_list_pdf import HEADER, _send, table_pdf

CHAT = "/api/v1/chat/message"
STOCK = [
    HEADER,
    ("PORTA ESCOVA AZUL", "6", "8,5"),
    ("PORTA ESCOVA INFANTIL C/2PCS", "9", "6"),
    ("PAPEL SULFITE A4 NEVADO 500 FLS", "4", "32,5"),
    ("TIRA PELOS COM 20 FOLHAS", "24", "5"),
    ("BLOCO ADESIVO 100 FOLHAS", "8", "4"),
    ("BALDE AZUL 10L", "3", ""),
    ("ESPREMEDOR INOX", "11", "12"),
]


class FakeAI(BaseChatModel):
    """Triagem para vendas, busca no PDF e entao a resposta que o teste escolheu."""

    answer: str = "SEM_INFORMACAO: não achei"
    verdict: str = "OK"

    @property
    def _llm_type(self) -> str:
        return "falsa"

    def bind_tools(self, tools: Any, **_kwargs: Any) -> Any:
        clone = self.model_copy()
        object.__setattr__(clone, "offered", [getattr(tool, "name", "") for tool in tools])
        return clone

    def _generate(self, messages: list[BaseMessage], *_args: Any, **_kwargs: Any) -> ChatResult:
        offered = getattr(self, "offered", [])
        assert "create_reservation" not in offered
        if ROUTE_TOOL.name in offered:
            choice = {"assigned_agent": "sales", "intent": "compra"}
            reply = AIMessage("", tool_calls=[{"name": ROUTE_TOOL.name, "args": choice, "id": "r"}])
        elif "Você confere respostas" in str(messages[0].content):
            reply = AIMessage(self.verdict)
        elif "search_knowledge_base" in offered and not any(isinstance(m, ToolMessage) for m in messages):
            question = str(messages[-1].content)
            reply = AIMessage("", tool_calls=[
                {"name": "search_products", "args": {"query": question}, "id": "a"},
                {"name": "search_knowledge_base", "args": {"query": question}, "id": "b"},
            ])
        else:
            reply = AIMessage(self.answer)
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.fixture
def visitor(rag_admin_client: Any) -> TestClient:  # noqa: F811
    """Um visitante sem conta, em uma loja com a lista de estoque em PDF."""
    client, _ = rag_admin_client
    assert _send(client, "estoque.pdf", table_pdf(STOCK)).status_code == 201
    client.cookies.clear()
    client.headers.pop("Authorization", None)
    return client


def _use(client: TestClient, llm: Any = None) -> None:
    state = client.app.state
    state.chat_service = ChatService(
        settings=state.settings, rag_service=state.rag_service, llm=llm, use_configured_llm=False
    )


class Talk:
    def __init__(self, client: TestClient, llm: Any = None) -> None:
        _use(client, llm)
        self.client, self.session = client, None
        self.last: dict[str, Any] = {}

    def say(self, text: str) -> str:
        answer = self.client.post(CHAT, json={"message": text, "session_id": self.session})
        assert answer.status_code == 200, answer.text
        self.last = answer.json()
        self.session = self.last["session_id"]
        return self.last["response"]


@pytest.mark.asks_name
@pytest.mark.parametrize("llm", [None, FakeAI()], ids=["sem IA", "com IA"])
def test_visitor_reserves_a_product_that_is_only_in_the_pdf(visitor: TestClient, llm: Any) -> None:
    talk = Talk(visitor, llm)
    assert "nome" in talk.say("tem espremedor?")
    # O nome basta: a pergunta de antes e respondida sem ele repetir
    reply = talk.say("jeff")
    assert reply.startswith("Prazer, Jeff!")
    assert "Espremedor Inox\nPreço: R$ 12,00\nEstoque: 10 unidades" in reply
    assert "quantas unidades" in reply

    assert "Quantas unidades você quer?" in talk.say("vou querer")
    assert "tenho 10 unidades" in talk.say("15")
    reply = talk.say("2")
    assert "2x Espremedor Inox" in reply and "R$ 24,00" in reply and "receber em casa" in reply
    reply = talk.say("receber em casa")
    assert "Telefone" in reply and "Nome" not in reply
    reply = talk.say("11 98888-7777")

    with visitor.app.state.db_manager.session_factory() as db:
        saved = db.scalar(select(Reservation))
        product = db.get(Product, saved.product_id)
        assert (saved.quantity, saved.customer_name, saved.unit_price) == (2, "Jeff", Decimal("12.00"))
        assert product.workflow_status == "DRAFT" and product.inventory.sellable_quantity == 8
    assert f"/reservas/{saved.reservation_code}" in reply
    # A proxima pessoa ja ve o saldo novo, e o nome nao e perguntado de novo
    assert "Estoque: 8 unidades" in talk.say("tem espremedor?")
    # O item continua fora do site
    assert "Espremedor" not in visitor.get("/").text
    assert visitor.get(f"/produto/{product.slug}").status_code == 404


def test_the_link_opens_and_the_customer_pays(visitor: TestClient) -> None:
    talk = Talk(visitor)
    talk.say("quero reservar 1 espremedor para receber em casa, meu nome é Ana Lima")
    reply = talk.say("11988887777")
    link = next(word for word in reply.split() if word.startswith("/reservas/"))
    page = visitor.get(link)
    assert "Espremedor Inox" in page.text and "Entrar ou criar conta" in page.text and "LISTA-" not in page.text

    login_with_2fa(visitor, **CUSTOMER_LOGIN_PAYLOAD)
    assert "resv-pay-form" in visitor.get(link).text
    code = link.rsplit("/", 1)[1]
    quote = visitor.post(f"/api/v1/reservations/{code}/quote", json={"shipping_cep": "01310-100"})
    assert quote.json() == {"shipping_fee": "19.90", "total": "31.90"}


@pytest.mark.asks_name
def test_who_has_an_account_is_not_asked(visitor: TestClient) -> None:
    login_with_2fa(visitor, **CUSTOMER_LOGIN_PAYLOAD)
    assert "Espremedor Inox" in Talk(visitor).say("tem espremedor?")


@pytest.mark.asks_name
def test_name_in_the_first_message_is_enough(visitor: TestClient) -> None:
    reply = Talk(visitor).say("Oi, sou o Jeff, tem espremedor?")
    assert "Espremedor Inox" in reply and "seu nome" not in reply


@pytest.mark.asks_name
def test_a_question_instead_of_the_name_asks_again_and_is_kept(visitor: TestClient) -> None:
    talk = Talk(visitor)
    talk.say("tem espremedor?")
    assert "nome" in talk.say("e balde, tem?")
    reply = talk.say("me chamo Carla")
    assert "Espremedor" in reply or "Balde" in reply


@pytest.mark.asks_name
def test_store_questions_do_not_need_a_name(visitor: TestClient) -> None:
    assert "seu nome" not in Talk(visitor).say("qual o horário de funcionamento?")


def test_typo_finds_the_product(visitor: TestClient) -> None:
    reply = Talk(visitor).say("Tem sufitie")
    assert "Papel Sulfite A4 Nevado 500 FLS\nPreço: R$ 32,50\nEstoque: 3 unidades" in reply
    assert "Tira" not in Talk(visitor).say("tem folha sulfite?")


def test_blocked_answer_becomes_the_stock_card_and_not_a_person(visitor: TestClient) -> None:
    ai = FakeAI(answer="Temos o espremedor, ótimo para laranja, por R$ 12,00.", verdict="FALTA: ótimo para laranja")
    talk = Talk(visitor, ai)
    reply = talk.say("tem espremedor?")
    assert "Espremedor Inox\nPreço: R$ 12,00" in reply and not talk.last["requires_human_handoff"]
    # Caracteristica que a loja nao informou continua com uma pessoa
    talk.say("o espremedor funciona em 220?")
    assert talk.last["requires_human_handoff"]


def test_invented_reservation_never_reaches_the_customer(visitor: TestClient) -> None:
    ai = FakeAI(answer="Sua reserva foi feita. Código RES-20261228-084659.")
    talk = Talk(visitor, ai)
    reply = talk.say("me arruma um espremedor aí")
    assert "RES-" not in reply and "Ainda não fiz a sua reserva" in reply
    with visitor.app.state.db_manager.session_factory() as db:
        assert db.scalar(select(Reservation)) is None


def test_many_options_are_numbered_and_one_is_chosen(visitor: TestClient) -> None:
    talk = Talk(visitor)
    reply = talk.say("quero reservar porta escova")
    assert "1. Porta Escova" in reply and "2. Porta Escova" in reply and "Qual delas" in reply
    second = reply.split("2. ")[1].split("\n")[0]
    reply = talk.say("a segunda")
    assert reply.startswith(second) and "Quantas unidades" in reply


def test_item_without_price_goes_to_the_team(visitor: TestClient) -> None:
    talk = Talk(visitor)
    assert "a confirmar com a loja" in talk.say("tem balde?")
    talk.say("vou querer")
    assert talk.last["requires_human_handoff"]


def test_question_in_the_middle_keeps_the_reservation_open(visitor: TestClient) -> None:
    talk = Talk(visitor, FakeAI(answer="Temos, sim."))
    talk.say("quero reservar o espremedor")
    reply = talk.say("vocês também têm sulfite?")
    assert "Temos, sim." in reply and "Espremedor Inox, quantas unidades" in reply
    assert "1x Espremedor Inox" in talk.say("só uma")


def test_a_new_list_updates_price_and_stock(visitor: TestClient, rag_admin_client: Any) -> None:  # noqa: F811
    from app.services import stock_list_service

    talk = Talk(visitor)
    talk.say("quero reservar 1 espremedor para receber em casa, meu nome é Ana Lima, 11988887777")
    state = visitor.app.state
    with state.db_manager.session_factory() as db:
        manager = state.rag_service.vector_store_manager
        old = stock_list_service.item_named(db, manager, "espremedor inox")
        assert old is not None and old.units == 9
        new = stock_list_service.ListItem(old.name, 30, Decimal("15.00"), old.document_id + 1)
        product = stock_list_service.product_for(db, new)
        assert product.price == Decimal("15.00") and product.inventory.quantity_available == 30
        product.is_active = False
        db.commit()
        assert stock_list_service.item_named(db, manager, "espremedor inox") is None


def test_giving_up_closes_the_reservation(visitor: TestClient) -> None:
    talk = Talk(visitor)
    talk.say("quero reservar o espremedor")
    talk.say("deixa pra lá, não quero mais")
    reply = talk.say("tem bloco adesivo?")
    assert reply.startswith("Bloco Adesivo") and "Espremedor" not in reply


def test_another_product_in_the_middle_does_not_mix_the_two(visitor: TestClient) -> None:
    talk = Talk(visitor)
    talk.say("quero reservar um espremedor")
    reply = talk.say("tem bloco adesivo?")
    assert "Bloco Adesivo 100 Folhas\nPreço" in reply and "E de Espremedor Inox, quantas" in reply
    assert "2x Espremedor Inox" in talk.say("2")
    talk.say("e bloco adesivo, tem?")
    reply = talk.say("quero esse")
    assert reply.startswith("Bloco Adesivo") and "Quantas unidades" in reply


@pytest.mark.parametrize(("message", "answering", "quantity"), [
    ("quero 2", False, 2), ("quero duas cafeteiras", False, 2), ("3 unidades", False, 3), ("só uma", False, 1),
    ("duas", True, 2), ("4", True, 4), ("duas", False, None), ("vou querer a porta escova", False, None),
    ("quero uma informação", False, None), ("quero comprar um espremedor", False, None), ("quero uma", False, 1),
    ("quero uma e receber em casa", False, 1), ("separa um pra mim", False, 1), ("só um espremedor", False, 1), ("cafeteira 3 xícaras", False, None), ("11 98888-7777", True, None),
    ("quero reservar a AX-001", False, None), ("quero pagar R$ 50", True, None),
])
def test_quantity(message: str, answering: bool, quantity: int | None) -> None:
    assert said_quantity(message, answering=answering) == quantity


@pytest.mark.parametrize(("message", "waiting", "name"), [
    ("Jeff", "tem x?", "Jeff"), ("é Maria da Silva", "tem x?", "Maria da Silva"), ("oi, jeff", "tem x?", "Jeff"),
    ("meu nome é joão tem cafeteira?", None, "João"), ("sou o Jeff, tem café?", None, "Jeff"),
    ("sou o fornecedor", None, None), ("Jeff", None, None), ("cafeteira", "tem cafeteira?", None),
    ("prefiro não dizer", "tem x?", None), ("tem ou não?", "tem x?", None), ("por que?", "tem x?", None),
])
def test_name(message: str, waiting: str | None, name: str | None) -> None:
    assert told_name(message, waiting=waiting) == name


def test_quantity_next_to_the_product_name() -> None:
    name = "Cafeteira Italiana 3 Xícaras"
    assert said_quantity("retirar na loja 2 cafeteiras", product=name) == 2
    assert said_quantity("retirar na loja uma cafeteira", product=name) is None
    assert said_quantity("a cafeteira de 3 xícaras", product=name) is None


def test_a_suggestion_is_not_a_fake_reservation() -> None:
    def reply(text: str) -> str:
        result = {"final_response": text, "tool_results": []}
        return no_fake_reservation(result, agent="sales", state={"messages": [], "current_message": "x"})["final_response"]  # type: ignore[typeddict-item]

    for kept in ("Separei uma opção mais em conta.", "Separei esta alternativa.", "Quer que eu separe para você?"):
        assert reply(kept) == kept
    for false in ("Separei 2 unidades para você.", "Reserva confirmada!", "Já reservei o espremedor.", "Está separado."):
        assert "Ainda não fiz" in reply(false)


@pytest.mark.parametrize("module", ["app.rag.vector_store", "app.rag.chains", "app.services.stock_list_service"])
def test_each_part_can_be_loaded_first(module: str) -> None:
    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-600:]


def test_when_he_decided_to_buy() -> None:
    shown = {"shown_products": [{"name": "Espremedor Inox"}, {"name": "Balde Azul"}]}
    offer = "Quer que eu separe para você?"
    assert wants_to_buy("vou querer", {}, "")
    assert wants_to_buy("sim", shown, offer) and wants_to_buy("2", shown, offer)
    assert wants_to_buy("quero o balde", shown, "")
    assert not wants_to_buy("não vou querer", shown, offer)
    assert not wants_to_buy("sim", {}, offer)
    assert not wants_to_buy("quero o endereço", shown, "")
    assert not wants_to_buy("coloca no carrinho, vou levar", shown, offer)
    assert said_position("a segunda", 2) == 1 and said_position("opção 3", 2) is None


def test_product_in_three_lines() -> None:
    assert one_per_line("Caneta | Preço: R$ 2,00 | Estoque: 5 un.\nLápis | R$ 1,00 | Estoque: 1 un.") == (
        "Caneta\nPreço: R$ 2,00\nEstoque: 5 unidades\n\nLápis\nPreço: R$ 1,00\nEstoque: 1 unidade"
    )
    assert one_per_line("O frete é grátis | consulte") == "O frete é grátis | consulte"
