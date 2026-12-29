"""Tool calling na triagem e nas duvidas no meio de um formulario, com um modelo simulado."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, get_args

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
import pytest
from sqlalchemy import func, select

from app.agents import side_question
from app.agents.chat_service import ChannelEnvelope, ChatService
from app.agents.fact_check import has_question, without_questions
from app.agents.graph import build_multi_agent_graph
from app.agents.orchestrator import ROUTE_TOOL, VALID_AGENTS, RouteChoice, read_route
from app.agents.state import AgentRuntime
from app.database.models import Candidate, HumanHandoff
from app.evals.store import EvalStore
from app.rag.rag_service import RagService
from app.tools.registry import ToolContext

Reply = AIMessage | Exception
TROCA = "Quero trocar uma garrafa que veio com defeito"


def call(name: str, **args: Any) -> AIMessage:
    return AIMessage("", tool_calls=[{"name": name, "args": args, "id": "c1"}])


class Scripted(BaseChatModel):
    """Cada papel da IA responde o que o teste mandar; `seen` guarda quem foi chamado e com quais ferramentas."""

    route: Any = None
    doubt: Any = None
    verdict: str = "OK"
    seen: list[tuple[str, list[str]]] = []
    offered: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> Scripted:
        assert "tool_choice" not in kwargs
        return self.model_copy(update={"offered": [tool.name for tool in tools]})

    def _generate(self, messages: list[BaseMessage], *_args: Any, **_kwargs: Any) -> ChatResult:
        role, answer = self._answer(str(messages[0].content), messages)
        self.seen.append((role, self.offered))
        if isinstance(answer, Exception):
            raise answer
        return ChatResult(generations=[ChatGeneration(message=answer)])

    def _answer(self, system: str, messages: list[BaseMessage]) -> tuple[str, Reply]:
        if "Orchestrator Agent" in system:
            return "triagem", self.route(self.offered)
        if "Você tira dúvidas" in system:
            return "duvida", self.doubt([m for m in messages if isinstance(m, ToolMessage)])
        if "Você confere respostas" in system:
            return "conferente", AIMessage(self.verdict)
        if "Retorne APENAS um objeto JSON" in system:
            return "campos", AIMessage("{}")
        return "redacao", AIMessage("Texto escrito pela IA.")

    def roles(self) -> list[str]:
        return [role for role, _tools in self.seen]


@pytest.fixture
def talk() -> Iterator[Callable[..., Any]]:
    store = EvalStore()
    with store.fresh(None) as (db, settings):

        def run(llm: Scripted | None, *turns: str) -> list[Any]:
            service = ChatService(settings=settings, llm=llm, use_configured_llm=False)
            replies: list[Any] = []
            for turn in turns:
                session = replies[-1].session_id if replies else None
                replies.append(service.process_message(db, envelope=ChannelEnvelope(text=turn, session_id=session, channel="web")))
            return replies

        run.db, run.settings = db, settings  # type: ignore[attr-defined]
        yield run
    store.close()


def scripted(**given: Any) -> Scripted:
    return Scripted(seen=[], **given)


# --- Triagem -----------------------------------------------------------------


def test_the_model_can_only_choose_an_agent_that_exists() -> None:
    options = set(get_args(RouteChoice.model_fields["assigned_agent"].annotation))
    # Ao catalogo so chega o gestor verificado, por regra em codigo
    assert options == VALID_AGENTS - {"catalog_manager"}


def test_route_comes_from_the_tool(talk: Callable[..., Any]) -> None:
    llm = scripted(route=lambda _tools: call(ROUTE_TOOL.name, assigned_agent="product", intent="duvida_produto"))
    reply = talk(llm, "A chaleira apita quando ferve")[0]
    assert (reply.agent_trace[1], reply.intent) == ("product", "duvida_produto")
    assert llm.seen[0] == ("triagem", [ROUTE_TOOL.name])


@pytest.mark.parametrize(
    ("content", "agent"),
    [
        ('{"assigned_agent": "Exchange", "confidence": "alta", "requires_human_handoff": "false"}', "exchange"),
        ('```json\n{"assigned_agent": "sales", "handoff_priority": "maxima"}\n```', "sales"),
        ('{"assigned_agent": "gerente"}', None),
        ("Vou encaminhar para vendas.", None),
        ("[1]", None),
        ("", None),
    ],
)
def test_route_written_as_text_still_works(content: str, agent: str | None) -> None:
    chosen = read_route(AIMessage(content))
    assert (chosen and chosen["assigned_agent"]) == agent
    if chosen:
        assert chosen["requires_human_handoff"] is False
        assert chosen["confidence"] == 0.85 and chosen["handoff_priority"] == "medium"


def test_a_bad_answer_never_becomes_an_error_for_the_customer(talk: Callable[..., Any]) -> None:
    """No modo da loja publicada, resposta fora do formato cai nas regras em vez de derrubar a conversa."""
    llm = scripted(route=lambda _tools: call(ROUTE_TOOL.name, assigned_agent="gerente", confidence="alta"))
    ctx = ToolContext(db=talk.db, rag_service=RagService(settings=talk.settings), session_id="s", settings=talk.settings)
    graph = build_multi_agent_graph(AgentRuntime(tool_ctx=ctx, llm=llm, strict_llm=True))
    state = graph.invoke({"session_id": "s", "channel": "web", "messages": [], "current_message": "Quais as especificações da chaleira elétrica?"})
    assert state["assigned_agent"] == "product"


class Refused(Exception):
    status_code = 400


def test_model_that_refuses_the_tool_is_asked_in_text(talk: Callable[..., Any]) -> None:
    def route(tools: list[str]) -> Reply:
        return Refused("tool_use_failed") if tools else AIMessage('{"assigned_agent": "inventory", "intent": "saldo"}')

    llm = scripted(route=route)
    assert talk(llm, "A chaleira apita quando ferve")[0].agent_trace[1] == "inventory"
    assert [tools for role, tools in llm.seen if role == "triagem"] == [[ROUTE_TOOL.name], []]


# --- Duvida no meio do formulario ----------------------------------------------


@pytest.mark.parametrize(
    ("start", "agent", "still_asks"),
    [
        (TROCA, "exchange", "Número do pedido"),
        ("Sou do fornecedor e preciso agendar a entrega de mercadoria", "receiving_schedule", "empresa"),
        ("Vocês estão com vaga para vendedor?", "recruitment", "nome completo"),
    ],
)
def test_doubt_is_answered_and_the_form_goes_on(
    talk: Callable[..., Any], start: str, agent: str, still_asks: str
) -> None:
    llm = scripted(
        doubt=lambda done: AIMessage("Aos sábados fechamos às 14h.") if done else call("search_knowledge_base", query="sábado")
    )
    reply = talk(llm, start, "Que horas vocês fecham no sábado?")[-1]
    assert reply.assigned_agent == agent
    assert reply.response.startswith("Aos sábados fechamos às 14h.\n") and still_asks in reply.response
    assert "search_knowledge_base" in [item["tool"] for item in reply.tool_results]
    offered = {name for role, tools in llm.seen if role == "duvida" for name in tools}
    assert offered <= {"search_knowledge_base", "search_products", "get_product_details"}


def test_the_doubt_can_never_write(talk: Callable[..., Any]) -> None:
    """O modelo pede para cadastrar e para chamar alguem: o registro de ferramentas recusa."""
    for tool, args in (("register_candidate", {"full_name": "Ana Lima"}), ("create_human_handoff", {"reason": "teste"})):
        llm = scripted(doubt=lambda done, tool=tool, args=args: AIMessage("Fechamos às 14h.") if done else call(tool, **args))
        reply = talk(llm, "Vocês estão com vaga para vendedor?", "Que horas fecham no sábado?")[-1]
        refused = [item for item in reply.tool_results if item["tool"] == tool]
        assert refused and refused[0]["error_code"] == "TOOL_PERMISSION_DENIED"
    for model in (Candidate, HumanHandoff):
        assert talk.db.scalar(select(func.count()).select_from(model)) == 0


@pytest.mark.parametrize(
    ("answer", "verdict"),
    [("Você recebe em 7 dias.", "FALTA: recebe em 7 dias"), ("SEM_INFORMACAO", "OK")],
)
def test_what_the_store_never_said_does_not_go_out(talk: Callable[..., Any], answer: str, verdict: str) -> None:
    llm = scripted(doubt=lambda _done: AIMessage(answer), verdict=verdict)
    reply = talk(llm, TROCA, "Em quantos dias recebo o dinheiro de volta?")[-1]
    assert reply.response.startswith(side_question.NOT_FOUND) and "7 dias" not in reply.response
    # "dinheiro de volta" nao e a forma de pagamento
    assert "Forma de pagamento" in reply.response


def test_no_extra_call_when_the_customer_only_answers(talk: Callable[..., Any]) -> None:
    llm = scripted()
    talk(llm, TROCA, "Paguei no pix e vou aí na segunda às 10h")
    assert "duvida" not in llm.roles()


@pytest.mark.parametrize("doubt", [AIMessage(side_question.NO_QUESTION), RuntimeError("fora do ar")])
def test_form_goes_on_without_an_answer(talk: Callable[..., Any], doubt: Reply) -> None:
    reply = talk(scripted(doubt=lambda _done: doubt), TROCA, "Pode ser sábado às 10h?")[-1]
    assert reply.response == "Texto escrito pela IA." and reply.assigned_agent == "exchange"


# --- O que e pergunta nao vira dado --------------------------------------------


@pytest.mark.parametrize(
    ("text", "told"),
    [
        ("Que horas vocês fecham no sábado?", ""),
        ("Em quantos dias eu recebo o dinheiro de volta", ""),
        ("Paguei no pix, que horas fecham sábado?", "Paguei no pix"),
        ("Bom dia, vocês aceitam pix", ""),
        ("Queria saber qual o salário", ""),
        ("tenho 5 anos de caixa. como funciona?", "tenho 5 anos de caixa."),
    ],
)
def test_question_is_not_an_answer(text: str, told: str) -> None:
    assert has_question(text) and without_questions(text) == told


@pytest.mark.parametrize(
    "text", ["Cartão de crédito, amanhã às 14:30", "email ana@x.com.br, pedido AX-1.2", "Me chamo Ana e trabalhei em loja"]
)
def test_answer_is_kept_whole(text: str) -> None:
    assert not has_question(text) and without_questions(text) == text


@pytest.mark.parametrize(
    "text",
    ["Há 2 anos trabalho com vendas", "Como caixa, 2 anos", "Trabalhei no estoque e como caixa", "Fui vendedor, a loja fechou"],
)
def test_answer_that_starts_like_a_question_is_kept(text: str) -> None:
    assert without_questions(text) == text


def test_forms_ignore_questions_without_ai(talk: Callable[..., Any]) -> None:
    visit = talk(None, TROCA, "Que horas vocês fecham no sábado?")[-1].response
    assert "Dia e horário que pretende ir" in visit
    job = talk(None, "Vocês estão com vaga para vendedor?", "Meu nome é Ana Paula Lima e trabalhei dois anos como caixa")[-1].response
    assert "Obrigado, Ana Paula Lima!" in job
    saved = talk.db.scalars(select(Candidate)).one()
    assert "vaga para vendedor" not in f"{saved.experience_summary}{saved.interview_answers_json}"
