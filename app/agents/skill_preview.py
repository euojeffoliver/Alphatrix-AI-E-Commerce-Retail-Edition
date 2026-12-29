"""Respostas de teste no painel, com o catalogo de verdade e sem gravar nada."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.agents.ai_security import sanitize_ai_output
from app.agents.answer_check import check_answer
from app.agents.base import agent_prompt, run_llm_tool_loop
from app.agents.operation_info_agent import operation_info_prompt
from app.agents.knowledge_gap import GAP_MARKER, apply_store_name
from app.agents.state import AgentRuntime, AgentState
from app.config import Settings
from app.services import agent_instructions, service_skills
from app.services.ai_usage_service import usage_scope
from app.services.conversation_review import Exchange
from app.services.llm_factory import chat_choice, get_chat_model
from app.services.service_skills import SkillText
from app.services.store_config_service import get_store_settings_snapshot
from app.tools.registry import ToolContext

_NO_ANSWER = "Não tenho essa informação. (No atendimento de verdade, um atendente seria chamado.)"


def _answer(
    db: Session, settings: Settings, rag_service: Any, llm: Any, message: str, skills: list[SkillText], *,
    agent: str = "sales", guidance: dict[str, str] | None = None, history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    ctx = ToolContext(
        db=db, rag_service=rag_service, session_id="teste-no-painel", settings=settings, channel="web",
        service_skills=skills, read_only=True, agent_guidance=guidance,
    )
    runtime = AgentRuntime(
        tool_ctx=ctx, llm=llm, strict_llm=True, model_name=chat_choice(settings, agent)[1]
    )
    state: AgentState = {
        "messages": list(history or []), "current_message": message, "working_memory": {}, "channel": "web",
    }
    prompt = operation_info_prompt(runtime) if agent == "operation_info" else agent_prompt(agent, runtime)
    outcome = run_llm_tool_loop(agent_name=agent, system_prompt=prompt, state=state, runtime=runtime)
    text, tools, _sources = outcome or ("", [], [])
    checked = check_answer({"final_response": text, "tool_results": tools}, state=state, runtime=runtime, agent=agent)
    reply = str(checked["final_response"]).strip()
    if not reply or GAP_MARKER in reply:
        reply = _NO_ANSWER
    name = str(get_store_settings_snapshot(db, settings=settings).get("store_name") or "")
    return {
        "reply": apply_store_name(sanitize_ai_output(reply, settings), name),
        "opened": [skill.name for skill in ctx.opened_skills],
    }


def compare(
    db: Session,
    settings: Settings,
    rag_service: Any,
    *,
    message: str,
    draft: dict[str, str],
    skill_id: int | None = None,
    llm: Any = None,
) -> dict[str, Any]:
    """Responde duas vezes com o catalogo de verdade, sem gravar conversa, reserva ou carrinho."""
    others = [skill for skill in service_skills.published(db) if skill.id != skill_id]
    candidate = SkillText(None, **service_skills.clean(draft))
    model = llm or get_chat_model(settings, agent="sales")
    with usage_scope(agent="teste_de_ficha"):
        without = _answer(db, settings, rag_service, model, message, others)
        with_skill = _answer(db, settings, rag_service, model, message, [*others, candidate])
    return {
        "without": without["reply"],
        "with": with_skill["reply"],
        "used": candidate.name in with_skill["opened"],
    }


def answer_again(
    db: Session, settings: Settings, rag_service: Any, exchange: Exchange, text: str, *, llm: Any = None
) -> str:
    """A resposta que a pergunta de um cliente real teria com o texto sugerido."""
    guidance = {**agent_instructions.published(db), exchange.agent: text}
    with usage_scope(agent="avaliacao"):
        answer = _answer(
            db, settings, rag_service, llm or get_chat_model(settings, agent=exchange.agent), exchange.question,
            service_skills.published(db), agent=exchange.agent, guidance=guidance, history=exchange.history,
        )
    return str(answer["reply"])
