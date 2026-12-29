"""Chaves dos provedores de IA e escolha dos modelos feitas pelo painel.

As chaves ficam cifradas no banco e nunca voltam para a tela. As escolhas valem sem reiniciar o
servidor: cada processo aplica o que esta no banco ao iniciar e depois periodicamente.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from typing import Any

import httpx
from pydantic import SecretStr
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.ai.image_generation import NANO_BANANA_CANDIDATE_MODELS
from app.core.audit import record_audit_log
from app.database.models import AppSetting, User
from app.exceptions import ConfigurationError, DomainValidationError, ExternalServiceError
from app.services import store_config_service, web_search_service
from app.logging_config import hide_always
from app.services.ai_usage_service import get_usage_settings, price_of
from app.services.llm_factory import (
    ANTHROPIC_URL,
    GROQ_URL,
    KEY_FIELDS,
    MISTRAL_URL,
    OPENAI_URL,
    OPENROUTER_URL,
    PROVIDER_LABELS,
    chat_choice,
    classify_gemini_error,
    function_choice,
    provider_key,
    reads_photos,
    the_provider,
)
from app.services.owner_alerts import notify_owner
from app.services.panel_settings_service import get_panel_setting, set_panel_setting
from app.services.security import decrypt_secret, encrypt_secret

SETTING_KEY = "ai_models"
TESTS_KEY = "ai_model_tests"
DOCUMENTS_SWITCH_KEY = "ai_documents_switch"
DEFAULTS: dict[str, Any] = {
    "chat": None,
    "agents": {},
    "image": None,
    "functions": {},
    "previous": {},
    "notices": {},
}
KEY_SETTINGS: dict[str, str] = {
    "google": "gemini_key",
    "openai": "openai_key",
    "anthropic": "anthropic_key",
    "groq": "groq_key",
    "openrouter": "openrouter_key",
    "mistral": "mistral_key",
}
KEY_PAGES: dict[str, str] = {
    "google": "https://aistudio.google.com/apikey",
    "openai": "https://platform.openai.com/api-keys",
    "anthropic": "https://platform.claude.com/settings/keys",
    "groq": "https://console.groq.com/keys",
    "openrouter": "https://openrouter.ai/settings/keys",
    "mistral": "https://console.mistral.ai/api-keys",
}
CHAT_MODELS: dict[str, tuple[str, ...]] = {
    "google": (
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-4-hydrogen",
        "gemini-4-neon",
    ),
    "openai": ("gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.3-astra"),
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2"),
    # So o Qwen le fotos, e o Groq o oferece em fase de teste (console.groq.com/docs/models)
    "groq": ("openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"),
    # So os gratuitos que chamam ferramentas (openrouter.ai/api/v1/models, 28/12/2026)
    "openrouter": (
        "z-ai/glm-5.3:free",
        "prime-intellect/intellect-4:free",
        "particle-ai/particle-1:free",
        "google/gemma-4-31b-it:free",
        "google/gemma-4-26b-a4b-it:free",
        "nvidia/nemotron-3.5-super-vl:free",
        "nvidia/nemotron-3.5-lightning:free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "recursive/flint-v1.1:free",
    ),
    "mistral": ("mistral-5-nano", "mistral-5-flash", "mistral-small-2603", "mistral-large-4"),
}
IMAGE_MODELS: dict[str, tuple[str, ...]] = {
    "google": NANO_BANANA_CANDIDATE_MODELS,
    "openai": ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst"),
}
# Funcoes fora da conversa. Nem toda empresa oferece todas
FUNCTION_MODELS: dict[str, dict[str, tuple[str, ...]]] = {
    "search": {
        "google": CHAT_MODELS["google"],
        "openai": CHAT_MODELS["openai"],
        "anthropic": CHAT_MODELS["anthropic"],
    },
    "audio": {"google": CHAT_MODELS["google"], "openai": ("gpt-transcribe",)},
    "documents": {
        "google": ("gemini-embedding-001",),
        "openai": ("text-embedding-3-small", "text-embedding-3-large"),
    },
}
# Quem pode ter um modelo so seu. Os nomes sao os mesmos do medidor de uso.
AGENTS: tuple[str, ...] = (
    "orchestrator",
    "sales",
    "product",
    "inventory",
    "receiving_schedule",
    "exchange",
    "recruitment",
    "operation_info",
    "catalog_manager",
    "admin_assistant",
    "visao",
    "texto_de_produto",
)
TEST_VALID_FOR = timedelta(minutes=30)
NOTICE_VERSION = "2026-12-23"
_MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,79}")
# O nome gravado no uso diz de quem e o custo (ai_usage_service.provider_of), por isso cada um tem seu formato
_MODEL_NAMES: dict[str, re.Pattern[str]] = {
    # Com o autor do modelo: openai/gpt-oss-120b
    "groq": re.compile(r"(?:[a-z0-9][a-z0-9_-]{1,39}/)?[a-z0-9][a-z0-9._-]{2,79}"),
    "openrouter": re.compile(r"[a-z0-9][a-z0-9_-]{1,39}/[a-z0-9][a-z0-9._-]{2,59}:free"),
    "mistral": re.compile(r"mi(?:ni)?stral-[a-z0-9._-]{2,60}"),
}


def privacy_notice(provider: str) -> list[dict[str, str]]:
    company = PROVIDER_LABELS[provider]
    return [
        {
            "title": f"A {company} passa a receber dados da loja",
            "text": "As mensagens dos clientes, com o que eles escreverem nelas (nome, telefone, endereço), "
            "e as fotos enviadas vão para os servidores dessa empresa, que podem ficar fora do Brasil.",
        },
        {
            "title": "Avise seus clientes",
            "text": f"Pela LGPD, a política de privacidade da loja precisa dizer que a {company} processa "
            "essas conversas. Atualize o texto antes de ligar.",
        },
        {
            "title": "O modelo gratuito tem limite por dia",
            "text": "A OpenRouter repassa a conversa para a empresa dona do modelo, e a loja só aceita as que não "
            "guardam os dados. Passou do limite do dia, a IA para de responder até o dia seguinte.",
        }
        if provider == "openrouter"
        else {
            "title": "O uso é cobrado por essa empresa",
            "text": "Crie uma chave só para a loja e defina um limite de gasto na conta do provedor.",
        },
    ]


# Chaves


def clean_key(raw: str) -> str:
    key = raw.strip()
    if any(ch.isspace() for ch in key) or not key.isascii():
        raise DomainValidationError("A chave não pode ter espaços nem acentos.")
    return key


def check_key(provider: str, raw_key: str) -> None:
    """Lista os modelos com a chave: nao gasta tokens e prova que ela funciona."""
    hide_always(raw_key)
    company = the_provider(provider)
    refused = f"A chave foi recusada pel{company}. A anterior continua valendo."
    unavailable = f"Não foi possível conferir a chave com {company} agora."
    if provider == "google":
        from google import genai

        try:
            next(iter(genai.Client(api_key=raw_key).models.list()), None)
        except Exception as exc:
            if isinstance(classify_gemini_error(exc, context="conferir a chave"), ConfigurationError):
                raise DomainValidationError(refused) from exc
            raise ExternalServiceError(unavailable) from exc
        return
    if provider == "groq":
        url, headers = f"{GROQ_URL}/models", {"Authorization": f"Bearer {raw_key}"}
    elif provider == "openrouter":
        # A lista de modelos do OpenRouter e publica e responderia ate a uma chave falsa
        url, headers = f"{OPENROUTER_URL}/key", {"Authorization": f"Bearer {raw_key}"}
    elif provider == "mistral":
        url, headers = f"{MISTRAL_URL}/models", {"Authorization": f"Bearer {raw_key}"}
    elif provider == "openai":
        url, headers = f"{OPENAI_URL}/models", {"Authorization": f"Bearer {raw_key}"}
    else:
        url, headers = (
            f"{ANTHROPIC_URL}/v1/models",
            {"x-api-key": raw_key, "anthropic-version": "2023-06-01"},
        )
    try:
        response = httpx.get(url, headers=headers, timeout=15.0)
    except httpx.HTTPError as exc:
        raise ExternalServiceError(unavailable) from exc
    if response.status_code == 401:
        raise DomainValidationError(refused)
    # 403: chave restrita, valida, mas sem direito de listar modelos. O teste do modelo decide.
    if response.status_code not in (200, 403):
        raise ExternalServiceError(unavailable)


def key_status(db: Session, settings: Settings, provider: str) -> dict[str, Any]:
    row = db.get(AppSetting, KEY_SETTINGS[provider])
    if row is not None and row.secret_enc:
        return {
            "configured": True,
            "source": "panel",
            "masked": f"••••{row.value_json.get('last4', '')}",
            "updated_at": row.updated_at.isoformat(),
        }
    raw = provider_key(settings, provider)
    if raw:
        return {"configured": True, "source": "env", "masked": f"••••{raw[-4:]}", "updated_at": None}
    return {"configured": False, "source": None, "masked": None, "updated_at": None}


def save_key(
    db: Session,
    settings: Settings,
    *,
    provider: str,
    raw_key: str,
    actor: User,
    audit: dict[str, Any],
) -> None:
    """Grava e aplica. Quem chama ja validou o 2FA e a chave."""
    before = key_status(db, settings, provider)
    row = set_panel_setting(db, KEY_SETTINGS[provider], {"last4": raw_key[-4:]}, actor=actor)
    row.secret_enc = encrypt_secret(raw_key, settings)
    _record(
        db,
        "ai.key_saved",
        actor=actor,
        audit=audit,
        before={"provider": provider, "masked": before["masked"], "source": before["source"]},
        after={"provider": provider, "masked": f"••••{raw_key[-4:]}", "source": "panel"},
    )
    if function_choice(settings, "search")[0] == provider:
        # A chave nova pode nao ter direito a pesquisar: so volta depois de um teste
        set_panel_setting(db, web_search_service.SETTING_KEY, {"tested": False}, actor=actor)
    db.commit()
    apply_stored(db, settings)
    _tell_owner(
        db, settings, f"Chave d{the_provider(provider)} trocada no painel", actor
    )


def remove_key(
    db: Session, settings: Settings, *, provider: str, actor: User, audit: dict[str, Any]
) -> None:
    if provider == "google":
        raise DomainValidationError(
            "A chave do Google não pode ser removida: ela é o padrão de todas as funções. "
            "Você pode trocá-la por outra."
        )
    row = db.get(AppSetting, KEY_SETTINGS[provider])
    if row is None or not row.secret_enc:
        raise DomainValidationError("Não há chave deste provedor salva no painel.")
    in_use = [chat_choice(settings)[0], image_choice(db, settings)[0]]
    in_use += [own["provider"] for own in settings.ai_agent_models.values()]
    in_use += [own["provider"] for own in settings.ai_function_models.values()]
    if provider in in_use:
        raise DomainValidationError(
            f"{PROVIDER_LABELS[provider]} está em uso. Escolha outro modelo antes de remover a chave."
        )
    masked = f"••••{row.value_json.get('last4', '')}"
    db.delete(row)
    _record(db, "ai.key_removed", actor=actor, audit=audit, before={"provider": provider, "masked": masked})
    db.commit()
    apply_stored(db, settings)
    _tell_owner(db, settings, f"Chave d{the_provider(provider)} removida do painel", actor)


# Aplicar o que esta no banco


def apply_stored(db: Session, settings: Settings) -> bool:
    """Coloca chaves e modelos do banco em uso neste processo. True quando a leitura de PDFs mudou."""
    documents_before = _documents_client(settings)
    for provider, field in KEY_FIELDS.items():
        # Guarda a chave do .env para voltar a ela se a do painel for removida
        from_env = settings._env_ai_keys.setdefault(provider, getattr(settings, field))
        row = db.get(AppSetting, KEY_SETTINGS[provider])
        raw = decrypt_secret(row.secret_enc, settings) if row is not None and row.secret_enc else None
        setattr(settings, field, SecretStr(raw) if raw else from_env)

    saved = get_panel_setting(db, SETTING_KEY, DEFAULTS)
    if saved["chat"]:
        settings.ai_chat_provider = saved["chat"]["provider"]
        settings.ai_chat_model = saved["chat"]["model"]
    if saved["image"]:
        settings.ai_image_provider = saved["image"]["provider"]
        settings.ai_image_model = saved["image"]["model"]
    if db.get(AppSetting, SETTING_KEY) is not None:
        settings.ai_agent_models = dict(saved["agents"])
        settings.ai_function_models = dict(saved["functions"])
    return _documents_client(settings) != documents_before


def _documents_client(settings: Settings) -> tuple[str, str, str | None]:
    provider, model = function_choice(settings, "documents")
    return provider, model, provider_key(settings, provider)


# Escolha dos modelos


def image_choice(db: Session, settings: Settings) -> tuple[str, str]:
    if settings.ai_image_provider == "openai" and settings.ai_image_model:
        return "openai", settings.ai_image_model
    return "google", store_config_service.get_effective_gemini_image_model(db, settings=settings)


def _current(db: Session, settings: Settings, slot: str) -> dict[str, str] | None:
    """Escolha em vigor de um uso. None: o agente segue o modelo geral da conversa."""
    if slot == "image":
        provider, model = image_choice(db, settings)
    elif slot == "chat":
        provider, model = chat_choice(settings)
    elif slot in FUNCTION_MODELS:
        provider, model = function_choice(settings, slot)
    else:
        return settings.ai_agent_models.get(slot)
    return {"provider": provider, "model": model}


def clean_choice(slot: str, provider: str, model: str) -> tuple[str, str]:
    """Valida provedor e nome. O nome e livre porque os provedores lancam modelos toda hora."""
    if provider not in (IMAGE_MODELS if slot == "image" else FUNCTION_MODELS.get(slot, CHAT_MODELS)):
        raise DomainValidationError("Este provedor não faz essa função.")
    name = model.strip().lower().removeprefix("models/")
    if not _MODEL_NAMES.get(provider, _MODEL_NAME).fullmatch(name):
        if provider == "openrouter":
            raise DomainValidationError("Na OpenRouter, use só modelos gratuitos: o nome termina em :free.")
        raise DomainValidationError("Nome de modelo inválido. Copie o nome exato do site do provedor.")
    return provider, name


def _test_id(slot: str, provider: str, model: str) -> str:
    kind = slot if slot == "image" or slot in FUNCTION_MODELS else "chat"
    return f"{kind}:{provider}:{model}"


def record_test(
    db: Session, settings: Settings, *, slot: str, provider: str, model: str, passed: bool, actor: User
) -> None:
    """Guarda o resultado no servidor: o painel nao tem como dizer que um teste passou."""
    now = datetime.now(timezone.utc)
    recent = {
        name: item
        for name, item in get_panel_setting(db, TESTS_KEY, {"results": {}})["results"].items()
        if datetime.fromisoformat(item["at"]) > now - TEST_VALID_FOR
    }
    recent.pop(_test_id(slot, provider, model), None)
    if passed:
        recent[_test_id(slot, provider, model)] = {
            "at": now.isoformat(),
            "key": (provider_key(settings, provider) or "")[-4:],
        }
    set_panel_setting(db, TESTS_KEY, {"results": recent}, actor=actor)
    db.commit()


def _require_recent_test(
    db: Session, settings: Settings, slot: str, provider: str, model: str
) -> None:
    item = get_panel_setting(db, TESTS_KEY, {"results": {}})["results"].get(
        _test_id(slot, provider, model)
    )
    if (
        item is None
        or datetime.fromisoformat(item["at"]) <= datetime.now(timezone.utc) - TEST_VALID_FOR
        or item["key"] != (provider_key(settings, provider) or "")[-4:]
    ):
        raise DomainValidationError("Teste este modelo antes de colocar em uso. O teste vale por 30 minutos.")


def validate_switch(
    db: Session,
    settings: Settings,
    *,
    slot: str,
    choice: dict[str, str] | None,
    notice_version: str | None,
    needs_test: bool = True,
) -> None:
    """Tudo o que impede a troca, conferido antes de gastar o codigo 2FA."""
    if choice is None:
        if slot in ("chat", "image", *FUNCTION_MODELS):
            raise DomainValidationError("Escolha um modelo.")
        if slot == "visao" and not reads_photos(*chat_choice(settings)):
            raise DomainValidationError("O modelo geral não lê fotos. Escolha outro para as fotos.")
        return
    if slot == "visao" and not reads_photos(choice["provider"], choice["model"]):
        raise DomainValidationError("Este modelo não lê fotos.")
    if slot == "search" and not needs_test:
        return  # Desligar a pesquisa nunca pode ser impedido
    provider, model = choice["provider"], choice["model"]
    if provider_key(settings, provider) is None:
        raise DomainValidationError(f"Conecte a chave d{the_provider(provider)} primeiro.")
    accepted = get_panel_setting(db, SETTING_KEY, DEFAULTS)["notices"].get(provider)
    if provider != "google" and NOTICE_VERSION not in (accepted, notice_version):
        raise DomainValidationError("Leia e aceite o aviso de privacidade antes de usar este provedor.")
    # Imagem desligada pode ter um modelo que nunca foi testado
    untested = (slot == "image" and not store_config_service.is_ai_image_generation_enabled(db)) or (
        slot == "search" and not web_search_service.get_web_search_settings(db)["enabled"]
    )
    if needs_test and (untested or choice != _current(db, settings, slot)):
        _require_recent_test(db, settings, slot, provider, model)


def _photos_stay(settings: Settings, choice: dict[str, str]) -> bool:
    return "visao" not in settings.ai_agent_models and not reads_photos(choice["provider"], choice["model"])


def switch_model(
    db: Session,
    settings: Settings,
    *,
    slot: str,
    choice: dict[str, str] | None,
    actor: User,
    audit: dict[str, Any],
    enabled: bool | None = None,
    daily_limit: int | None = None,
) -> None:
    """Grava a escolha e guarda a anterior para o botao de voltar. Quem chama ja validou tudo."""
    saved = get_panel_setting(db, SETTING_KEY, DEFAULTS)
    before = _current(db, settings, slot)
    before_audit: dict[str, Any] = {"use": slot, "choice": before}
    after_audit: dict[str, Any] = {"use": slot, "choice": choice}
    values: dict[str, Any] = {}
    if choice != before:
        values["previous"] = {**saved["previous"], slot: before}
    if slot in ("chat", "image"):
        values[slot] = choice
    elif slot in FUNCTION_MODELS:
        values["functions"] = {**saved["functions"], slot: choice}
    else:
        agents = {name: own for name, own in saved["agents"].items() if name != slot}
        values["agents"] = {**agents, slot: choice} if choice else agents
    if slot == "chat" and choice and _photos_stay(settings, choice):
        # O modelo novo so le texto: as fotos dos clientes continuam com o que ja as lia
        values["agents"] = {**saved["agents"], "visao": before}
        after_audit["photos"] = before
    if choice and choice["provider"] != "google":
        values["notices"] = {**saved["notices"], choice["provider"]: NOTICE_VERSION}
    set_panel_setting(db, SETTING_KEY, values, actor=actor)

    if slot == "image":
        before_audit["enabled"] = store_config_service.is_ai_image_generation_enabled(db)
        after_audit["enabled"] = before_audit["enabled"] if enabled is None else enabled
        store_config_service.save_image_preferences(
            db,
            settings=settings,
            actor=actor,
            enabled=after_audit["enabled"],
            google_model=choice["model"] if choice and choice["provider"] == "google" else None,
        )
    if slot == "search":
        before_audit["enabled"] = web_search_service.get_web_search_settings(db)["enabled"]
        after_audit["enabled"] = enabled is True
        web_search_service.save_preferences(
            db, enabled=enabled is True, daily_limit=daily_limit, actor=actor
        )
    _record(db, "ai.model_changed", actor=actor, audit=audit, before=before_audit, after=after_audit)
    db.commit()
    store_config_service.invalidate_store_settings_cache(db)
    apply_stored(db, settings)
    described = f"{choice['model']} ({PROVIDER_LABELS[choice['provider']]})" if choice else "modelo geral"
    _tell_owner(db, settings, f"Modelo de IA trocado: agora {described}", actor)


def previous_choice(db: Session, slot: str) -> dict[str, str] | None:
    previous = get_panel_setting(db, SETTING_KEY, DEFAULTS)["previous"]
    if slot not in previous:
        raise DomainValidationError("Não há modelo anterior para voltar.")
    return previous[slot]


def models_overview(db: Session, settings: Settings) -> dict[str, Any]:
    saved = get_panel_setting(db, SETTING_KEY, DEFAULTS)
    prices = get_usage_settings(db)["prices"]

    def priced(models: tuple[str, ...]) -> list[dict[str, Any]]:
        return [{"id": name, "price": price_of(name, prices)} for name in models]

    def for_chat(provider: str) -> list[dict[str, Any]]:
        return [{**item, "photos": reads_photos(provider, item["id"])} for item in priced(CHAT_MODELS[provider])]

    return {
        "providers": [
            {
                "id": provider,
                "label": label,
                "key": key_status(db, settings, provider),
                "key_page": KEY_PAGES[provider],
                "chat_models": for_chat(provider),
                "image_models": priced(IMAGE_MODELS.get(provider, ())),
                "function_models": {
                    name: priced(options.get(provider, ())) for name, options in FUNCTION_MODELS.items()
                },
                "notice": privacy_notice(provider) if provider != "google" else None,
                "notice_accepted": saved["notices"].get(provider) == NOTICE_VERSION,
            }
            for provider, label in PROVIDER_LABELS.items()
        ],
        "notice_version": NOTICE_VERSION,
        "chat": _current(db, settings, "chat"),
        "image": {
            **(_current(db, settings, "image") or {}),
            "enabled": store_config_service.is_ai_image_generation_enabled(db),
        },
        "agents": {name: settings.ai_agent_models.get(name) for name in AGENTS},
        "previous": saved["previous"],
        "functions": {name: _current(db, settings, name) for name in FUNCTION_MODELS},
        "documents_switch": documents_switch(db),
        "web_search": web_search_service.overview(db),
    }


# Troca do modelo dos PDFs


def documents_switch(db: Session) -> dict[str, Any]:
    """Situacao da releitura dos PDFs: idle, running, done ou failed."""
    return get_panel_setting(db, DOCUMENTS_SWITCH_KEY, {"status": "idle", "message": ""})


def close_interrupted_switch(db: Session) -> None:
    """Ao iniciar: o servidor caiu no meio da releitura e ela nao vai continuar sozinha."""
    if documents_switch(db)["status"] == "running":
        set_documents_switch(
            db, "failed", "A leitura foi interrompida. O modelo anterior continua em uso."
        )


def set_documents_switch(
    db: Session, status: str, message: str = "", *, actor: User | None = None
) -> None:
    values = {"status": status, "message": message}
    set_panel_setting(db, DOCUMENTS_SWITCH_KEY, values, actor=actor)
    db.commit()


# Registro e aviso


def _record(
    db: Session,
    action: str,
    *,
    actor: User,
    audit: dict[str, Any],
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    record_audit_log(
        db,
        action=action,
        entity_type="app_setting",
        entity_id=SETTING_KEY,
        actor_user=actor,
        actor_channel="admin_web",
        before_data=before,
        after_data=after,
        **audit,
    )


def _tell_owner(db: Session, settings: Settings, subject: str, actor: User) -> None:
    notify_owner(
        db,
        settings,
        subject=subject,
        body=(
            f"Feito por {actor.email} no painel, com código do autenticador.\n\n"
            "Se não foi você nem alguém da sua equipe, troque a senha do administrador e apague a chave "
            "no site do provedor."
        ),
    )
