"""Pergunta do cliente sobre a entrega vai para a loja; quem vem descarregar mercadoria vai para o agendamento."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest

from app.agents.chat_service import ChannelEnvelope, ChatService
from app.agents.orchestrator import ROUTE_TOOL
from app.evals.store import EvalStore
from app.services.store_config_service import update_store_settings

PRAZO = "Qual o prazo de entrega?"
TROCA = "Quero trocar um produto"
DEADLINE = "até 7 dias úteis"


class Model(BaseChatModel):
    """A triagem escolhe sempre `route`; `asked` conta quantas vezes ela foi chamada."""

    route: str = "sales"
    asked: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "delivery"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Model:
        return self

    def _generate(self, messages: list[BaseMessage], *_args: Any, **_kwargs: Any) -> ChatResult:
        system = str(messages[0].content)
        if "Orchestrator Agent" in system:
            self.asked.append(str(messages[-1].content))
            args = {"assigned_agent": self.route, "intent": "escolha_da_ia"}
            answer = AIMessage("", tool_calls=[{"name": ROUTE_TOOL.name, "args": args, "id": "r1"}])
        elif "Você tira dúvidas" in system:
            answer = AIMessage("SEM_PERGUNTA")
        elif "Você confere respostas" in system:
            answer = AIMessage("OK")
        elif "Retorne APENAS um objeto JSON" in system:
            answer = AIMessage("{}")
        else:
            # Devolve o prazo que recebeu nas instrucoes, como faria um modelo de verdade
            lines = [line for line in system.splitlines() if "Prazo de entrega" in line]
            answer = AIMessage(lines[0] if lines else "Texto escrito pela IA.")
        return ChatResult(generations=[ChatGeneration(message=answer)])


# Uma loja para o arquivo todo: cada conversa tem a propria sessao
@pytest.fixture(scope="module")
def talk() -> Iterator[Callable[..., list[Any]]]:
    store = EvalStore()
    with store.fresh(None) as (db, settings):
        update_store_settings(db, payload={"business_hours": {"delivery_days": "7"}}, settings=settings)
        db.commit()

        def run(llm: Model | None, *turns: str) -> list[Any]:
            service = ChatService(settings=settings, llm=llm, use_configured_llm=False)
            replies: list[Any] = []
            for turn in turns:
                session = replies[-1].session_id if replies else None
                replies.append(service.process_message(db, envelope=ChannelEnvelope(text=turn, session_id=session, channel="web")))
            return replies

        yield run
    store.close()


def agents(replies: list[Any]) -> list[str]:
    return [reply.agent_trace[1] for reply in replies]


@pytest.mark.parametrize("with_ai", [False, True])
@pytest.mark.parametrize(
    "question",
    [
        PRAZO, "quanto tempo demora a entrega", "Quando chega meu pedido?", "Bom dia, quando chega meu pedido?",
        "Vocês entregam no meu bairro?", "Entrega em casa?", "Quanto é o frete?", "queria saber o prazo de entrega",
    ],
)
def test_customer_gets_the_deadline_of_the_store(talk: Callable[..., list[Any]], question: str, with_ai: bool) -> None:
    llm = Model(asked=[]) if with_ai else None
    reply = talk(llm, question)[0]
    assert agents([reply]) == ["operation_info"]
    assert DEADLINE in reply.response and "frete" in reply.response
    # Resposta curta: a ficha da loja inteira esconderia o prazo
    assert "Horário de funcionamento" not in reply.response
    # Pergunta clara nao gasta uma chamada de IA nem depende do acerto dela
    assert llm is None or llm.asked == []


@pytest.mark.parametrize("with_ai", [False, True])
@pytest.mark.parametrize(
    "message",
    [
        "Sou fornecedor, quero agendar uma entrega", "Preciso agendar a entrega de mercadoria",
        "Tenho uma carga para descarregar", "Quando posso entregar a mercadoria?",
        "Sou da transportadora, posso descarregar amanhã?", "Sou entregador e quero agendar recebimento de mercadoria",
    ],
)
def test_supplier_still_books_the_unloading(talk: Callable[..., list[Any]], message: str, with_ai: bool) -> None:
    llm = Model(asked=[]) if with_ai else None
    assert agents(talk(llm, message)) == ["receiving_schedule"]


@pytest.mark.parametrize(
    ("message", "without_ai"),
    [
        ("Quero agendar uma entrega", "receiving_schedule"),
        ("Quero agendar a entrega da minha compra", "operation_info"),
        ("O prazo de entrega já passou, cadê meu pedido?", "operation_info"),
        ("Minha entrega veio errada, o que faço?", "operation_info"),
        ("Quanto custa a cafeteira italiana e qual o prazo de entrega?", "operation_info"),
        ("Quero comprar uma cafeteira, vocês entregam?", "operation_info"),
        # A mesma palavra serve ao fone, ao cliente e ao fornecedor: a regra so da um palpite
        ("a bateria do fone descarrega rápido?", "sales"),
        ("o celular tá descarregando sozinho", "sales"),
        ("falo com o entregador como?", "operation_info"),
        ("quanto tempo demora pra chegar?", "operation_info"),
        ("sou cliente e o entregador sumiu, quando entregam?", "operation_info"),
        ("somos clientes de uma distribuidora, vocês entregam?", "operation_info"),
        ("quero agendar a entrega da mercadoria na minha casa", "operation_info"),
        ("Preciso remarcar a entrega que agendei com vocês", "receiving_schedule"),
        ("Aqui é da transportadora, qual o prazo de entrega?", "receiving_schedule"),
        ("entrega de nota fiscal 1234, que horas?", "receiving_schedule"),
        ("tem uma entrega pra vocês, onde deixo?", "receiving_schedule"),
    ],
)
def test_the_ai_decides_what_is_not_clear(talk: Callable[..., list[Any]], message: str, without_ai: str) -> None:
    llm = Model(route="product", asked=[])
    assert agents(talk(llm, message)) == ["product"] and len(llm.asked) == 1
    assert agents(talk(None, message)) == [without_ai]


@pytest.mark.parametrize("with_ai", [False, True])
def test_question_in_the_middle_of_an_exchange_is_answered_and_the_exchange_goes_on(
    talk: Callable[..., list[Any]], with_ai: bool
) -> None:
    llm = Model(asked=[]) if with_ai else None
    replies = talk(llm, TROCA, PRAZO, "Paguei no pix e vou aí na segunda às 10h")
    assert agents(replies) == ["exchange", "operation_info", "exchange"]
    assert DEADLINE in replies[1].response


@pytest.mark.parametrize("with_ai", [False, True])
@pytest.mark.parametrize("message", ["Paguei no pix. Qual o prazo de entrega?", "Paguei no pix e queria saber o prazo de entrega"])
def test_data_sent_with_the_question_is_kept_and_the_question_is_answered(
    talk: Callable[..., list[Any]], message: str, with_ai: bool
) -> None:
    llm = Model(asked=[]) if with_ai else None
    replies = talk(llm, TROCA, message, "O pedido chegou ontem")
    assert agents(replies) == ["exchange"] * 3
    assert "Forma de pagamento" not in replies[1].response and "Número do pedido" in replies[1].response
    assert DEADLINE in replies[1].response
    # A resposta do prazo vale so para a mensagem que perguntou
    assert DEADLINE not in replies[2].response


@pytest.mark.parametrize(
    ("start", "agent", "data"),
    [
        ("Vocês estão com vaga para vendedor?", "recruitment", "Meu nome é Ana Paula Lima e trabalhei como caixa"),
        ("Quero reservar a cafeteira italiana", "sales", "Meu nome é Ana Paula Lima"),
    ],
)
def test_other_forms_also_answer_and_go_on(talk: Callable[..., list[Any]], start: str, agent: str, data: str) -> None:
    replies = talk(None, start, f"{data}. Qual o prazo de entrega?", PRAZO)
    assert agents(replies) == [agent, agent, "operation_info"]
    assert DEADLINE in replies[1].response and len(replies[1].response) > len(replies[2].response)


@pytest.mark.parametrize(
    "message",
    ["quero 2 unidades e queria saber o prazo de entrega", "qual o prazo de entrega, o pedido foi pago no pix", TROCA + ", qual o prazo de entrega?"],
)
def test_in_doubt_the_message_stays_in_the_form(talk: Callable[..., list[Any]], message: str) -> None:
    replies = talk(None, TROCA, message)
    assert agents(replies) == ["exchange", "exchange"] and DEADLINE in replies[1].response


@pytest.mark.parametrize("question", [PRAZO, "oi, vcs entregam em casa? queria uma cafeteira"])
def test_customer_who_fell_into_the_booking_gets_out(talk: Callable[..., list[Any]], question: str) -> None:
    replies = talk(None, "Quero agendar uma entrega", question, "Quanto custa a cafeteira italiana?")
    assert agents(replies) == ["receiving_schedule", "operation_info", "sales"]


@pytest.mark.parametrize("with_ai", [False, True])
def test_real_supplier_stays_in_the_booking(talk: Callable[..., list[Any]], with_ai: bool) -> None:
    llm = Model(asked=[]) if with_ai else None
    replies = talk(llm, "Sou fornecedor, quero agendar uma entrega", PRAZO, "amanhã às 10h")
    assert agents(replies) == ["receiving_schedule"] * 3
    # O prazo da loja e o dos clientes: dito assim, o fornecedor nao se confunde
    assert "compras dos clientes" in replies[1].response and "calendário" in replies[1].response


@pytest.mark.parametrize(
    ("message", "agent"),
    [
        (TROCA, "exchange"), ("Quero trocar, a entrega veio com defeito", "exchange"),
        ("Tem vaga de entregador?", "recruitment"), ("sou entregador, tem vaga?", "recruitment"),
        ("Quero entregar meu currículo", "recruitment"),
        ("Quanto custa a cafeteira italiana?", "sales"), ("Quais os materiais da panela?", "sales"),
        ("Em quantos dias eu recebo o dinheiro de volta?", "sales"), ("Bom dia", "operation_info"),
    ],
)
def test_other_routes_are_kept(talk: Callable[..., list[Any]], message: str, agent: str) -> None:
    reply = talk(None, message)[0]
    assert agents([reply]) == [agent] and reply.intent != "delivery_info"
