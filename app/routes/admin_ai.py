"""Rotas do painel para chaves e modelos de IA, uso e gasto e pesquisa de produto na internet."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import User
from app.database.session import get_db
from app.exceptions import DomainValidationError
from app.routes.deps import (
    audit_context,
    get_app_settings,
    require_fresh_second_factor,
    require_settings_admin,
)
from app.services import ai_model_test_service as model_tests
from app.services import ai_models_service as models
from app.services import ai_quality_service as quality
from app.services import ai_usage_service as usage
from app.services import web_search_service as web
from app.services.ai_functions import build_embeddings
from app.services.llm_factory import classify_gemini_error, function_choice
from app.services.panel_settings_service import set_panel_setting

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/admin/ai", tags=["Admin AI"])


class ModelPrice(BaseModel):
    input: float = Field(..., ge=0, le=1000)
    output: float = Field(..., ge=0, le=1000)


class UsageSettingsRequest(BaseModel):
    prices: dict[str, ModelPrice] = Field(..., max_length=100)
    usd_brl: float = Field(..., gt=0, le=100)
    monthly_limit_brl: float = Field(..., ge=0, le=1_000_000)

    @field_validator("prices")
    @classmethod
    def _clean_names(cls, value: dict[str, ModelPrice]) -> dict[str, ModelPrice]:
        cleaned = {name.strip().removeprefix("models/"): price for name, price in value.items()}
        if any(not name or len(name) > 120 for name in cleaned):
            raise ValueError("Informe o nome do modelo.")
        return cleaned


Provider = Literal["google", "openai", "anthropic", "groq", "openrouter", "mistral"]


class CodeRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)


class KeyRequest(CodeRequest):
    api_key: SecretStr = Field(..., min_length=20, max_length=300)


class ModelChoice(BaseModel):
    provider: Provider
    model: str = Field(..., min_length=3, max_length=100)


class ModelTestRequest(ModelChoice):
    use: Literal["chat", "image", "search", "audio", "documents"]


class SwitchRequest(CodeRequest):
    # Vazio so para um agente voltar ao modelo geral
    choice: ModelChoice | None = None
    notice_version: str | None = Field(default=None, max_length=32)
    # So para imagem e pesquisa: ligar ou desligar
    enabled: bool | None = None
    # So para pesquisa: maximo por dia e aviso aceito
    daily_limit: int | None = Field(default=None, ge=1, le=1000)
    search_notice_version: str | None = Field(default=None, max_length=32)


@router.get("")
def get_ai_overview(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return {
        "usage": usage.usage_dashboard(db),
        "models": models.models_overview(db, settings),
    }


@router.put("/usage-settings")
def save_usage_settings(
    payload: UsageSettingsRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    values = {**payload.model_dump(), "alerted": ""}
    set_panel_setting(db, usage.SETTING_KEY, values, actor=user)
    record_audit_log(
        db,
        action="ai_usage.settings_saved",
        entity_type="app_setting",
        entity_id=usage.SETTING_KEY,
        actor_user=user,
        actor_channel="admin_web",
        after_data=values,
        **audit_context(request),
    )
    db.commit()
    return usage.usage_dashboard(db)


class QualitySettingsRequest(BaseModel):
    alerts: bool
    slow_seconds: int = Field(..., ge=5, le=120)
    keep_days: Literal[30, 90, 180, 365]
    keep_conversations_days: Literal[0, 365, 730, 1825] = 0


@router.get("/quality")
def get_quality(
    days: Literal["1", "7", "30"] = "7",
    only_problems: bool = False,
    db: Session = Depends(get_db),
    _user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    return quality.overview(db, days=int(days), only_problems=only_problems)


@router.put("/quality/settings")
def save_quality_settings(
    payload: QualitySettingsRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    values = payload.model_dump()
    set_panel_setting(db, quality.SETTING_KEY, values, actor=user)
    record_audit_log(
        db,
        action="ai_quality.settings_saved",
        entity_type="app_setting",
        entity_id=quality.SETTING_KEY,
        actor_user=user,
        actor_channel="admin_web",
        after_data=values,
        **audit_context(request),
    )
    db.commit()
    return quality.get_settings(db)


@router.put("/keys/{provider}")
def save_provider_key(
    provider: Provider,
    payload: KeyRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    raw_key = models.clean_key(payload.api_key.get_secret_value())
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="ai.key_2fa_failed"
    )
    checker = getattr(request.app.state, "ai_key_checker", None) or models.check_key
    checker(provider, raw_key)
    models.save_key(
        db, settings, provider=provider, raw_key=raw_key, actor=user, audit=audit_context(request)
    )
    if provider == function_choice(settings, "documents")[0]:
        request.app.state.rag_service.vector_store_manager.reset_embeddings()
    return models.models_overview(db, settings)


@router.post("/keys/{provider}/remove")
def remove_provider_key(
    provider: Provider,
    payload: CodeRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="ai.key_2fa_failed"
    )
    models.remove_key(db, settings, provider=provider, actor=user, audit=audit_context(request))
    return models.models_overview(db, settings)


@router.post("/models/test")
def try_model(
    payload: ModelTestRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    provider, model = models.clean_choice(payload.use, payload.provider, payload.model)
    if payload.use == "image":
        result = model_tests.test_image_model(
            settings,
            provider=provider,
            model=model,
            image_provider=getattr(request.app.state, "ai_test_image_provider", None),
        )
    elif payload.use in models.FUNCTION_MODELS:
        result = model_tests.test_function_model(
            settings, use=payload.use, provider=provider, model=model
        )
    else:
        result = model_tests.test_chat_model(
            settings, provider=provider, model=model, usage_config=usage.get_usage_settings(db)
        )
    models.record_test(
        db, settings, slot=payload.use, provider=provider, model=model, passed=result["passed"], actor=user
    )
    return {**result, "provider": provider, "model": model}


def _slot(name: str) -> str:
    if name not in ("chat", "image", *models.FUNCTION_MODELS, *models.AGENTS):
        raise DomainValidationError("Função de IA desconhecida.")
    return name


def _start_documents_switch(
    request: Request,
    background: BackgroundTasks,
    db: Session,
    settings: Settings,
    choice: dict[str, str],
    user: User,
) -> None:
    """Rele todos os PDFs depois da resposta: com muitos documentos, leva minutos."""
    if models.documents_switch(db)["status"] == "running":
        raise DomainValidationError("Os PDFs já estão sendo lidos. Espere terminar.")
    models.set_documents_switch(db, "running", "Lendo os PDFs com o modelo novo.", actor=user)
    sessions = request.app.state.db_manager.session_factory
    store = request.app.state.rag_service.vector_store_manager
    user_id, audit = user.id, audit_context(request)

    def work() -> None:
        with sessions() as task_db:
            actor = task_db.get(User, user_id)

            def commit() -> None:
                models.switch_model(
                    task_db, settings, slot="documents", choice=choice, actor=actor, audit=audit
                )

            try:
                model = (choice["provider"], choice["model"])
                embeddings = build_embeddings(settings, model)
                total = store.switch_embeddings(embeddings, commit, model=model)
            except Exception as exc:
                logger.exception("Troca do modelo de leitura de PDFs falhou")
                task_db.rollback()
                reason = classify_gemini_error(exc, context="ler os PDFs").message
                models.set_documents_switch(
                    task_db, "failed", f"{reason} O modelo anterior continua em uso.", actor=actor
                )
                return
            models.set_documents_switch(
                task_db, "done", f"PDFs lidos com o modelo novo: {total} trechos.", actor=actor
            )

    background.add_task(work)


@router.put("/models/{slot}")
def switch_model(
    slot: str,
    payload: SwitchRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    slot = _slot(slot)
    choice: dict[str, str] | None = None
    if payload.choice is not None:
        provider, model = models.clean_choice(slot, payload.choice.provider, payload.choice.model)
        choice = {"provider": provider, "model": model}
    turning_on = slot not in ("image", "search") or payload.enabled is True
    if slot == "search" and turning_on:
        accepted = web.get_web_search_settings(db)["notice_version"]
        if web.NOTICE_VERSION not in (accepted, payload.search_notice_version):
            raise DomainValidationError("Leia e aceite o aviso da pesquisa antes de ligar.")
    models.validate_switch(
        db,
        settings,
        slot=slot,
        choice=choice,
        notice_version=payload.notice_version,
        needs_test=turning_on,
    )
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="ai.model_2fa_failed"
    )
    if slot == "documents" and choice is not None:
        _start_documents_switch(request, background, db, settings, choice, user)
        return models.models_overview(db, settings)
    models.switch_model(
        db,
        settings,
        slot=slot,
        choice=choice,
        actor=user,
        audit=audit_context(request),
        enabled=payload.enabled,
        daily_limit=payload.daily_limit,
    )
    return models.models_overview(db, settings)


@router.post("/models/{slot}/previous")
def restore_previous_model(
    slot: str,
    payload: CodeRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_settings_admin),
) -> dict[str, Any]:
    slot = _slot(slot)
    if slot in ("search", "documents"):
        raise DomainValidationError("Escolha o modelo em Configurar.")
    choice = models.previous_choice(db, slot)
    # Sem novo teste: serve para sair rapido de um modelo que esta respondendo mal
    models.validate_switch(
        db, settings, slot=slot, choice=choice, notice_version=None, needs_test=False
    )
    require_fresh_second_factor(
        request, db, settings, user, payload.code, failed_action="ai.model_2fa_failed"
    )
    models.switch_model(
        db, settings, slot=slot, choice=choice, actor=user, audit=audit_context(request)
    )
    return models.models_overview(db, settings)
