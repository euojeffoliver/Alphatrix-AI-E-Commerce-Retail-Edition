"""Rotas do painel para melhorar o atendimento, os textos da IA, as skills e a avaliacao dos modelos."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.agents import skill_preview
from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import ServiceSkill, User
from app.database.session import get_db
from app.evals import live
from app.evals import panel as evals
from app.exceptions import DomainValidationError
from app.routes.admin_ai import CodeRequest, ModelChoice, Provider
from app.routes.deps import audit_context, get_app_settings, require_fresh_second_factor, require_settings_admin
from app.services import agent_instructions as instructions
from app.services import conversation_review
from app.services import reply_style as style
from app.services import service_skills as skills
from app.services.ai_usage_service import usage_scope
from app.services.llm_factory import get_chat_model

router = APIRouter(prefix="/api/v1/admin/ai", tags=["Admin AI quality"])


# Jeitos de atender


class SkillFields(BaseModel):
    name: str = Field(..., min_length=3, max_length=80)
    when_to_use: str = Field(..., min_length=10, max_length=300)
    instructions: str = Field(..., min_length=20, max_length=3000)


class SkillUpdate(SkillFields):
    code: str | None = Field(default=None, min_length=6, max_length=32)


class OptionalCode(BaseModel):
    code: str | None = Field(default=None, min_length=6, max_length=32)


class OrganizeRequest(BaseModel):
    text: str = Field(..., min_length=20, max_length=3000)


class SkillTestRequest(SkillFields):
    message: str = Field(..., min_length=2, max_length=500)
    skill_id: int | None = None


def _confirm_if_live(
    request: Request, db: Session, settings: Settings, user: User, skill: ServiceSkill, code: str | None
) -> None:
    """Mudar o que ja esta falando com clientes pede o codigo. Rascunho nao."""
    if not skill.is_active:
        return
    if not code:
        raise DomainValidationError("Este jeito de atender está em uso. Informe o código do autenticador.")
    require_fresh_second_factor(request, db, settings, user, code, failed_action="AI_SKILL_2FA_FAILED")


def _audit(
    request: Request, db: Session, user: User, action: str, skill: ServiceSkill, before: dict[str, Any] | None = None
) -> dict[str, Any]:
    db.flush()
    record_audit_log(
        db, action=action, entity_type="service_skill", entity_id=skill.id, actor_user=user,
        before_data=before, after_data=skills.snapshot(skill), **audit_context(request),
    )
    db.commit()
    return skills.overview(db)


@router.get("/skills")
def list_skills(_user: User = Depends(require_settings_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    return skills.overview(db)


@router.post("/skills", status_code=201)
def create_skill(
    request: Request, payload: SkillFields, user: User = Depends(require_settings_admin), db: Session = Depends(get_db)
) -> dict[str, Any]:
    return _audit(request, db, user, "AI_SKILL_CREATED", skills.create(db, payload.model_dump()))


@router.post("/skills/organize")
def organize_skill(
    payload: OrganizeRequest,
    _user: User = Depends(require_settings_admin),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    with usage_scope(agent="teste_de_ficha"):
        return skills.organize(get_chat_model(settings, agent="sales"), payload.text)


@router.post("/skills/test")
def test_skill(
    request: Request,
    payload: SkillTestRequest,
    _user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    return skill_preview.compare(
        db, settings, request.app.state.rag_service,
        message=payload.message, draft=payload.model_dump(include=set(SkillFields.model_fields)), skill_id=payload.skill_id,
    )


@router.put("/skills/{skill_id}")
def update_skill(
    request: Request, skill_id: int, payload: SkillUpdate, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    skill = skills.get(db, skill_id)
    values = payload.model_dump(exclude={"code"})
    skills.clean(values)
    _confirm_if_live(request, db, settings, user, skill, payload.code)
    before = skills.snapshot(skill)
    skills.change(db, skill, values)
    return _audit(request, db, user, "AI_SKILL_UPDATED", skill, before)


@router.post("/skills/{skill_id}/publish")
def publish_skill(
    request: Request, skill_id: int, payload: CodeRequest, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    skill = skills.get(db, skill_id)
    skills.check_can_publish(db, skill)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_SKILL_2FA_FAILED")
    skill.is_active = True
    return _audit(request, db, user, "AI_SKILL_PUBLISHED", skill)


@router.post("/skills/{skill_id}/unpublish")
def unpublish_skill(
    request: Request, skill_id: int, user: User = Depends(require_settings_admin), db: Session = Depends(get_db)
) -> dict[str, Any]:
    skill = skills.get(db, skill_id)
    skill.is_active = False
    return _audit(request, db, user, "AI_SKILL_UNPUBLISHED", skill)


@router.post("/skills/{skill_id}/previous")
def restore_skill(
    request: Request, skill_id: int, payload: OptionalCode, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    skill = skills.get(db, skill_id)
    _confirm_if_live(request, db, settings, user, skill, payload.code)
    before = skills.snapshot(skill)
    skills.restore(db, skill)
    return _audit(request, db, user, "AI_SKILL_RESTORED", skill, before)


@router.delete("/skills/{skill_id}")
def delete_skill(
    request: Request, skill_id: int, user: User = Depends(require_settings_admin), db: Session = Depends(get_db)
) -> dict[str, Any]:
    skill = skills.get(db, skill_id)
    if skill.is_active:
        raise DomainValidationError("Desligue antes de apagar.")
    record_audit_log(
        db, action="AI_SKILL_DELETED", entity_type="service_skill", entity_id=skill.id, actor_user=user,
        before_data=skills.snapshot(skill), **audit_context(request),
    )
    db.delete(skill)
    db.commit()
    return skills.overview(db)


# Tom e prompt da resposta


class StyleText(CodeRequest):
    tone: str = Field(..., min_length=3, max_length=20)
    prompt: str = Field(..., min_length=style.MIN_CHARS, max_length=style.MAX_CHARS)


class StyleIdeas(BaseModel):
    tone: str = Field(..., min_length=3, max_length=20)
    ideas: str = Field(default="", max_length=style.MAX_CHARS)


def _audit_style(request: Request, db: Session, user: User, action: str, before: dict[str, str]) -> dict[str, Any]:
    # Sem isto a primeira publicacao iria para a auditoria com o texto novo vazio
    db.flush()
    record_audit_log(
        db, action=action, entity_type="app_setting", entity_id=style.SETTING_KEY, actor_user=user,
        before_data=before, after_data=style.values(db), **audit_context(request), commit=True,
    )
    return style.overview(db)


@router.get("/style")
def read_style(_user: User = Depends(require_settings_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    return style.overview(db)


@router.post("/style/generate")
def generate_style(
    payload: StyleIdeas, _user: User = Depends(require_settings_admin), settings: Settings = Depends(get_app_settings)
) -> dict[str, str]:
    with usage_scope(agent="tom_de_voz"):
        return {"prompt": style.generate(get_chat_model(settings, agent="sales"), payload.tone, payload.ideas)}


@router.put("/style")
def publish_style(
    request: Request, payload: StyleText, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    style.clean(payload.tone, payload.prompt)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_STYLE_2FA_FAILED")
    before = style.values(db)
    style.save(db, payload.tone, payload.prompt, actor=user)
    return _audit_style(request, db, user, "AI_STYLE_PUBLISHED", before)


@router.post("/style/reset")
def reset_style(
    request: Request, payload: CodeRequest, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_STYLE_2FA_FAILED")
    before = style.values(db)
    style.reset(db, actor=user)
    return _audit_style(request, db, user, "AI_STYLE_RESET", before)


# Melhorar atendimento


class ImproveStart(CodeRequest):
    paid_plan: bool = False
    # Com o pedido do gestor, refaz a sugestao que esta aberta. Com a mensagem, e a resposta que ele daria
    request: str | None = Field(default=None, min_length=5, max_length=1000)
    message_id: int | None = None


class InstructionText(CodeRequest):
    text: str = Field(..., min_length=20, max_length=instructions.MAX_CHARS)


class InstructionBack(CodeRequest):
    # Sem numero, volta ao texto original do projeto
    version_id: int | None = None


def _audit_texts(
    request: Request, db: Session, user: User, action: str, agent: str, before: str | None, **details: Any
) -> None:
    record_audit_log(
        db, action=action, entity_type="agent_instruction", entity_id=agent, actor_user=user,
        before_data={"text": before}, after_data={"text": instructions.published(db).get(agent), **details},
        **audit_context(request), commit=True,
    )


@router.get("/improve")
def improve_overview(
    _user: User = Depends(require_settings_admin), db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)
) -> dict[str, Any]:
    return evals.improve_overview(db, settings)


@router.post("/improve", status_code=202)
def start_improvement(
    request: Request, payload: ImproveStart, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    if payload.message_id is not None:
        if not payload.request:
            raise DomainValidationError("Escreva como você responderia.")
        conversation_review.find(db, payload.message_id)
    elif payload.request:
        # A resposta a um cliente pode citar preco; o pedido vira regra e nao pode
        skills.check_store_text(payload.request)
    evals.check_improvement(settings)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_IMPROVE_2FA_FAILED")
    evals.start_improvement(
        db, settings, request.app.state.db_manager,
        paid_plan=payload.paid_plan, request=payload.request, message_id=payload.message_id,
    )
    record_audit_log(
        db, action="AI_IMPROVE_STARTED", entity_type="agent_instruction", actor_user=user,
        after_data={"message_id": payload.message_id, "request": payload.request}, **audit_context(request), commit=True,
    )
    return evals.improve_overview(db, settings)


@router.get("/improve/conversations")
def recent_conversations(_user: User = Depends(require_settings_admin), db: Session = Depends(get_db)) -> list[dict[str, Any]]:
    return conversation_review.recent(db)


@router.post("/improve/{result_id}/replay")
def replay_conversation(
    request: Request, result_id: str, _user: User = Depends(require_settings_admin), db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    evals.replay(db, settings, request.app.state.rag_service, result_id)
    return evals.improve_overview(db, settings)


@router.post("/improve/{result_id}/apply")
def apply_improvement(
    request: Request, result_id: str, payload: CodeRequest, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    evals.check_pending(settings, result_id)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_IMPROVE_2FA_FAILED")
    result = evals.apply_improvement(db, settings, result_id, user)
    _audit_texts(request, db, user, "AI_IMPROVE_APPLIED", result["agent"], result["base_text"], result=result_id)
    return evals.improve_overview(db, settings)


@router.post("/improve/{result_id}/undo")
def undo_improvement(
    request: Request, result_id: str, payload: CodeRequest, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_IMPROVE_2FA_FAILED")
    result = evals.undo_improvement(db, settings, result_id)
    _audit_texts(request, db, user, "AI_IMPROVE_UNDONE", result["agent"], result["text"], result=result_id)
    return evals.improve_overview(db, settings)


@router.post("/improve/{result_id}/dismiss")
def dismiss_improvement(
    result_id: str, _user: User = Depends(require_settings_admin), db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    evals.dismiss_improvement(settings, result_id)
    return evals.improve_overview(db, settings)


@router.get("/instructions")
def list_instructions(_user: User = Depends(require_settings_admin), db: Session = Depends(get_db)) -> dict[str, Any]:
    return instructions.overview(db)


@router.put("/instructions/{agent}")
def publish_instruction(
    request: Request, agent: str, payload: InstructionText, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    instructions.clean(agent, payload.text)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_TEXT_2FA_FAILED")
    before = instructions.published(db).get(agent)
    instructions.publish(db, agent, payload.text, actor=user)
    _audit_texts(request, db, user, "AI_TEXT_PUBLISHED", agent, before)
    return instructions.overview(db)


@router.post("/instructions/{agent}/back")
def back_instruction(
    request: Request, agent: str, payload: InstructionBack, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_TEXT_2FA_FAILED")
    before = instructions.published(db).get(agent)
    instructions.go_back(db, agent, payload.version_id)
    _audit_texts(request, db, user, "AI_TEXT_RESTORED", agent, before)
    return instructions.overview(db)


# Avaliacao dos modelos


class ModelChoice(BaseModel):
    provider: Provider
    model: str = Field(..., min_length=2, max_length=80)


class EvalStart(CodeRequest):
    models: list[ModelChoice] = Field(..., min_length=1, max_length=evals.MAX_MODELS)
    quick: bool = True
    paid_plan: bool = False
    with_skills: bool = True


@router.get("/evals")
def evals_overview(
    _user: User = Depends(require_settings_admin), db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)
) -> dict[str, Any]:
    return evals.overview(db, settings)


@router.post("/evals", status_code=202)
def start_eval(
    request: Request, payload: EvalStart, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    choices = evals.check_start(settings, [(item.provider, item.model) for item in payload.models])
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_EVAL_2FA_FAILED")
    evals.start(
        db, settings, request.app.state.db_manager,
        choices=choices, quick=payload.quick, paid_plan=payload.paid_plan, with_skills=payload.with_skills,
    )
    record_audit_log(
        db, action="AI_EVAL_STARTED", entity_type="ai_eval", actor_user=user,
        after_data={"models": [":".join(choice) for choice in choices], "quick": payload.quick},
        **audit_context(request), commit=True,
    )
    return evals.overview(db, settings)


@router.post("/evals/stop")
def stop_eval(
    request: Request, user: User = Depends(require_settings_admin), db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    evals.stop(settings)
    record_audit_log(
        db, action="AI_EVAL_STOPPED", entity_type="ai_eval", actor_user=user, **audit_context(request), commit=True
    )
    return evals.overview(db, settings)


# Conversa de teste


class LiveMessage(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    # Vazio na primeira mensagem
    session: str | None = Field(default=None, max_length=20)
    agent: str = Field(default="all", max_length=40)
    # Vazio usa os modelos que ja atendem os clientes
    choice: ModelChoice | None = None


class LiveEnd(BaseModel):
    session: str = Field(..., max_length=20)


@router.post("/live")
def live_message(
    payload: LiveMessage, _user: User = Depends(require_settings_admin), db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    choice = (payload.choice.provider, payload.choice.model) if payload.choice else None
    return live.ask(
        db, settings, session=payload.session, message=payload.message, agent=payload.agent, choice=choice
    )


@router.post("/live/end")
def end_live(payload: LiveEnd, _user: User = Depends(require_settings_admin)) -> dict[str, bool]:
    live.end(payload.session)
    return {"ended": True}


class DocumentsEvalStart(CodeRequest):
    answers: bool = False
    paid_plan: bool = False


@router.get("/evals/documents")
def documents_eval(
    _user: User = Depends(require_settings_admin), db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings)
) -> dict[str, Any]:
    return evals.documents_overview(db, settings)


@router.post("/evals/documents", status_code=202)
def start_documents_eval(
    request: Request, payload: DocumentsEvalStart, user: User = Depends(require_settings_admin),
    db: Session = Depends(get_db), settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    evals.check_documents(db, settings, answers=payload.answers)
    require_fresh_second_factor(request, db, settings, user, payload.code, failed_action="AI_EVAL_2FA_FAILED")
    evals.start_documents(
        db, settings, request.app.state.db_manager, answers=payload.answers, paid_plan=payload.paid_plan
    )
    record_audit_log(
        db, action="AI_EVAL_STARTED", entity_type="ai_eval", actor_user=user,
        after_data={"documents": True, "answers": payload.answers}, **audit_context(request), commit=True,
    )
    return evals.documents_overview(db, settings)


@router.get("/evals/{report_id}")
def eval_report(
    report_id: str, _user: User = Depends(require_settings_admin), settings: Settings = Depends(get_app_settings)
) -> dict[str, Any]:
    return evals.report(settings, report_id)
