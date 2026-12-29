"""Fabrica dos modelos de conversa, todos medidos do mesmo jeito.

A escolha do modelo vive em `Settings` (`ai_chat_provider`, `ai_chat_model`, `ai_agent_models`) e e
alterada pelo painel. Os enderecos dos provedores sao fixos: aceitar um endereco digitado permitiria
desviar as conversas dos clientes para outro servidor.
"""

from __future__ import annotations

import time
from typing import Any

from langchain_anthropic import ChatAnthropic
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatResult
from langchain_core.runnables import Runnable
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from app.config import Settings, get_settings
from app.exceptions import (
    AlphatrixBaseError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
)
from app.logging_config import hide_always, redact_sensitive_text
from app.services.ai_usage_service import record_usage

PROVIDER_LABELS: dict[str, str] = {
    "google": "Google",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "groq": "Groq",
    "openrouter": "OpenRouter",
    "mistral": "Mistral",
}
KEY_FIELDS: dict[str, str] = {
    "google": "google_api_key",
    "openai": "openai_api_key",
    "anthropic": "anthropic_api_key",
    "groq": "groq_api_key",
    "openrouter": "openrouter_api_key",
    "mistral": "mistral_api_key",
}
OPENAI_URL = "https://api.openai.com/v1"
ANTHROPIC_URL = "https://api.anthropic.com"
GROQ_URL = "https://api.groq.com/openai/v1"
OPENROUTER_URL = "https://openrouter.ai/api/v1"
MISTRAL_URL = "https://api.mistral.ai/v1"
# Falam a mesma lingua da OpenAI (Chat Completions), em outro endereco
_SAME_AS_OPENAI: dict[str, str] = {"groq": GROQ_URL, "openrouter": OPENROUTER_URL, "mistral": MISTRAL_URL}
# Nos modelos que raciocinam, o raciocinio tambem conta como saida; com pouco espaco a resposta vem vazia
_MIN_OUTPUT_WITH_REASONING = 8192
_REQUEST_TIMEOUT = 60.0
# Onde ha modelos so de texto, os que leem fotos. Nas outras empresas todos os da lista leem
_WITH_PHOTOS: dict[str, tuple[str, ...]] = {
    "groq": ("qwen/", "meta-models/"),
    "openrouter": (
        "google/gemma-4", "particle-ai/particle-1", "nvidia/nemotron-3.5-super-vl", "nvidia/nemotron-3-nano-omni",
    ),
}
# Estes modelos do Google aposentaram temperature e top_p
_GOOGLE_WITHOUT_SAMPLING = ("gemini-3.6", "gemini-3.7", "gemini-3.8", "gemini-4", "gemini-helium")


class _Metered:
    """Registra tokens, tempo e erro de cada chamada no medidor."""

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        started = time.perf_counter()
        model = str(getattr(self, "model_name", None) or getattr(self, "model", ""))
        try:
            result: ChatResult = super()._generate(messages, *args, **kwargs)  # type: ignore[misc]
        except Exception as exc:
            record_usage(model=model, started=started, error=exc)
            raise
        message = result.generations[0].message if result.generations else None
        usage = getattr(message, "usage_metadata", None) or {}
        record_usage(
            model=model,
            input_tokens=usage.get("input_tokens", 0),
            output_tokens=usage.get("output_tokens", 0),
            started=started,
        )
        return result


class MeteredChatModel(_Metered, ChatGoogleGenerativeAI):
    pass


class MeteredOpenAI(_Metered, ChatOpenAI):
    """GPT, pela API Responses."""


class _OpenRouterChat(ChatOpenAI):
    def _generate(self, *args: Any, **kwargs: Any) -> ChatResult:
        try:
            return super()._generate(*args, **kwargs)
        except (TypeError, ValueError) as exc:
            # A falha da empresa por tras do modelo pode vir dentro de uma resposta 200
            raise ExternalServiceError(
                "O modelo gratuito da OpenRouter não respondeu agora. Tente de novo ou escolha outro.",
                details={"ai_provider": "openrouter", "reason": redact_sensitive_text(str(exc))[:300]},
            ) from exc


class MeteredOpenRouter(_Metered, _OpenRouterChat):
    """Modelos gratuitos do OpenRouter."""


class MeteredMistral(_Metered, ChatOpenAI):
    def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload: dict[str, Any] = super()._get_request_payload(*args, **kwargs)
        # A API da Mistral so conhece o nome antigo deste campo
        if "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        return payload


class MeteredAnthropic(_Metered, ChatAnthropic):
    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        first = next((i for i, m in enumerate(messages) if not isinstance(m, SystemMessage)), None)
        if first is not None and isinstance(messages[first], AIMessage):
            # O historico e cortado e pode comecar pela loja; o Claude espera o cliente primeiro
            opening = HumanMessage(content="(continuação da conversa)")
            messages = [*messages[:first], opening, *messages[first:]]
        return super()._generate(messages, *args, **kwargs)


def the_provider(provider: str) -> str:
    """Nome com artigo, para montar frases: "o Google", "a OpenAI"."""
    return f"{'o' if provider == 'google' else 'a'} {PROVIDER_LABELS[provider]}"


def reads_photos(provider: str, model: str) -> bool:
    return provider not in _WITH_PHOTOS or model.startswith(_WITH_PHOTOS[provider])


def provider_key(settings: Settings, provider: str) -> str | None:
    if provider == "google" and not settings.is_gemini_configured:
        return None
    secret: SecretStr | None = getattr(settings, KEY_FIELDS[provider])
    return secret.get_secret_value() if secret is not None else None


def chat_choice(settings: Settings, agent: str | None = None) -> tuple[str, str]:
    """(provedor, modelo) da conversa, respeitando a escolha propria do agente quando existe."""
    own = settings.ai_agent_models.get(agent or "")
    if own:
        return own["provider"], own["model"]
    provider = settings.ai_chat_provider
    if settings.ai_chat_model:
        return provider, settings.ai_chat_model
    return "google", settings.gemini_llm_model


def function_choice(settings: Settings, name: str) -> tuple[str, str]:
    """(provedor, modelo) de `search`, `audio` ou `documents`."""
    own = settings.ai_function_models.get(name)
    if own:
        return own["provider"], own["model"]
    default = settings.gemini_embedding_model if name == "documents" else settings.gemini_llm_model
    return "google", default.removeprefix("models/")


def is_chat_configured(settings: Settings, agent: str | None = None) -> bool:
    return provider_key(settings, chat_choice(settings, agent)[0]) is not None


def missing_key_error(provider: str, action: str, /, **details: Any) -> ConfigurationError:
    env_var = KEY_FIELDS[provider].upper()
    return ConfigurationError(
        f"Erro de API KEY: {env_var} não está configurada ou é inválida. "
        f"Conecte a chave d{the_provider(provider)} em Configurações > IA para {action}.",
        details={"env_var": env_var, "ai_provider": provider, **details},
    )


def classify_gemini_error(
    exc: Exception,
    *,
    context: str = "Gemini",
    model_name: str | None = None,
) -> AlphatrixBaseError:
    """Traduz o erro de qualquer provedor de IA. `ai_provider` nos detalhes marca falha da IA."""
    if isinstance(exc, (ConfigurationError, DomainValidationError, ExternalServiceError)):
        return exc
    package = type(exc).__module__.partition(".")[0]
    provider = {
        "openai": "openai",
        "langchain_openai": "openai",
        "anthropic": "anthropic",
        "langchain_anthropic": "anthropic",
    }.get(package, "google")
    if provider == "openai":
        provider = _behind_openai_client(exc)
    if provider == "google":
        error = _classify_google_error(exc, context=context, model_name=model_name)
    else:
        error = _classify_status_error(exc, provider=provider, context=context, model_name=model_name)
    error.details.setdefault("ai_provider", provider)
    return error


def _behind_openai_client(exc: Exception) -> str:
    """Varias empresas usam o cliente da OpenAI; so o endereco chamado diz de quem e o erro."""
    url = str(getattr(getattr(exc, "request", None), "url", None) or "")
    return next((name for name, address in _SAME_AS_OPENAI.items() if url.startswith(address)), "openai")


def _classify_status_error(
    exc: Exception, *, provider: str, context: str, model_name: str | None
) -> AlphatrixBaseError:
    """Fora o Google, todas informam o status HTTP no proprio erro."""
    company = PROVIDER_LABELS[provider]
    status = getattr(exc, "status_code", None)
    reason = redact_sensitive_text(str(exc)).strip()[:300] or type(exc).__name__
    lowered = reason.lower()
    details = {
        "env_var": KEY_FIELDS[provider].upper(),
        "context": context,
        "reason": reason,
        "status": status,
    }
    if status in (401, 403):
        return ConfigurationError(
            f"Erro de API KEY: a {company} recusou a chave ao {context}. "
            "Confira se ela está ativa e se tem permissão para este modelo.",
            details=details,
        )
    details["model"] = model_name
    if status == 402 or "insufficient_quota" in lowered or "credit balance" in lowered:
        return ExternalServiceError(
            f"A conta da {company} está sem saldo. Adicione crédito na conta para continuar.",
            details={**details, "quota_type": "no_credit"},
        )
    if status == 429:
        return ExternalServiceError(
            f"A {company} recusou por excesso de uso (429) ao {context}. "
            "Aguarde ou confira os limites da conta.",
            details={**details, "quota_type": "rate_limit_exceeded"},
        )
    if status == 404 and "data policy" in lowered:
        return ConfigurationError(
            "Este modelo gratuito só funciona se a empresa puder guardar as conversas. Com clientes de verdade "
            "a loja não aceita isso: use-o só na avaliação dos modelos ou escolha outro.",
            details=details,
        )
    if status == 404:
        return ConfigurationError(
            f"O modelo '{model_name or 'configurado'}' não existe ou não está liberado para esta "
            f"chave da {company}.",
            details=details,
        )
    return ExternalServiceError(
        f"Erro ao consultar a {company} ({context}): {reason[:260]}", details=details
    )


def _classify_google_error(
    exc: Exception, *, context: str, model_name: str | None
) -> AlphatrixBaseError:
    """Troca o erro tecnico do Google por um aviso que o gestor entende, com o que fazer."""
    safe_reason = redact_sensitive_text(str(exc)).strip() or type(exc).__name__
    lowered = safe_reason.lower()

    code = getattr(exc, "code", None)
    if (isinstance(code, int) and code >= 500) or any(
        tok in lowered for tok in ("503 unavailable", "model is overloaded", "500 internal")
    ):
        return ExternalServiceError(
            "O Gemini está fora do ar ou sobrecarregado agora. Não é problema da sua chave: "
            "espere um minuto e tente de novo.",
            details={"model": model_name, "context": context, "status": code, "reason": safe_reason[:300]},
        )

    if any(
        tok in lowered
        for tok in (
            "api_key_invalid",
            "api key not valid",
            "invalid api key",
            "api_key_http_referrer_blocked",
            "api key expired",
            "expired api key",
            "unauthenticated",
            "permission_denied",
            "permission denied",
            "status_code=401",
            "status_code=403",
            "401 unauthorized",
            "403 forbidden",
        )
    ):
        return ConfigurationError(
            f"Erro de API KEY: a chave GOOGLE_API_KEY foi recusada ao {context}. "
            "Verifique se a chave no arquivo .env está correta, ativa e sem restrições.",
            details={"env_var": "GOOGLE_API_KEY", "context": context, "reason": safe_reason[:300]},
        )

    if any(tok in lowered for tok in ("429", "resource_exhausted", "quota", "rate limit")):
        is_free_tier_zero = "free_tier" in lowered and ("limit: 0" in lowered or "limit:0" in lowered)
        if is_free_tier_zero:
            msg = (
                f"Erro de cota na API Gemini (429): sua GOOGLE_API_KEY está no plano gratuito (Free Tier) "
                f"com limite zero (limit: 0) para {context}"
                f"{f' no modelo {model_name}' if model_name else ''}. "
                "Ative o faturamento (Pay-as-you-go / Tier 1) no Google AI Studio ou use uma chave com cota liberada; "
                "Visão e texto continuam disponíveis."
            )
        else:
            msg = (
                f"Erro de cota na API Gemini (429) ao {context}. "
                "Aguarde ou verifique o plano e os limites da sua GOOGLE_API_KEY no Google AI Studio."
            )
        return ExternalServiceError(
            msg,
            details={
                "env_var": "GOOGLE_API_KEY",
                "status": 429,
                "quota_type": "free_tier_zero_limit" if is_free_tier_zero else "rate_limit_exceeded",
                "model": model_name,
                "context": context,
                "reason": safe_reason[:300],
            },
        )

    if any(
        tok in lowered
        for tok in (
            "404",
            "not_found",
            "is not found for api version",
            "not supported for generatecontent",
            "not supported for embedcontent",
        )
    ):
        return ConfigurationError(
            f"Erro de modelo Gemini ao {context}: o modelo '{model_name or 'configurado'}' "
            "não foi encontrado ou não está liberado para esta GOOGLE_API_KEY.",
            details={"env_var": "GOOGLE_API_KEY", "model": model_name, "context": context, "reason": safe_reason[:300]},
        )

    return ExternalServiceError(
        f"Erro ao consultar a API Gemini ({context}): {safe_reason[:260]}",
        details={"model": model_name, "context": context, "reason": safe_reason[:300]},
    )


def get_chat_model(
    settings: Settings | None = None,
    *,
    agent: str | None = None,
    choice: tuple[str, str] | None = None,
    temperature: float | None = None,
) -> BaseChatModel:
    """Modelo de conversa escolhido no painel para `agent`, ou o de `choice` quando informado.

    Cada empresa aceita parametros diferentes; as diferencas ficam todas aqui, e o resto do
    sistema usa o modelo sem saber de quem ele e.
    """
    resolved = settings or get_settings()
    provider, model = choice or chat_choice(resolved, agent)
    key = provider_key(resolved, provider)
    if key is None:
        raise missing_key_error(provider, "usar a IA")
    hide_always(key)
    roomy = max(resolved.llm_max_output_tokens, _MIN_OUTPUT_WITH_REASONING)

    if provider == "groq":
        # O gratuito aceita 8 mil tokens por minuto: reservar `roomy` para a resposta estouraria sozinho
        return MeteredOpenAI(
            model=model,
            api_key=SecretStr(key),
            base_url=GROQ_URL,
            timeout=_REQUEST_TIMEOUT,
            max_tokens=resolved.llm_max_output_tokens,
            use_responses_api=False,
            reasoning_effort="low" if model.startswith("openai/gpt-oss") else None,
        )
    if provider == "openrouter":
        # Nos evals a conversa e inventada; com cliente real, so empresas que nao guardam os dados
        privacy = "allow" if resolved._invented_data else "deny"
        return MeteredOpenRouter(
            model=model,
            api_key=SecretStr(key),
            base_url=OPENROUTER_URL,
            timeout=_REQUEST_TIMEOUT,
            max_tokens=roomy,
            use_responses_api=False,
            reasoning_effort="low",
            extra_body={"provider": {"data_collection": privacy}},
        )
    if provider == "mistral":
        return MeteredMistral(
            model=model,
            api_key=SecretStr(key),
            base_url=MISTRAL_URL,
            timeout=_REQUEST_TIMEOUT,
            max_tokens=roomy,
            use_responses_api=False,
            # Sem o parametro, o Large 4 raciocina no maximo; os outros nao aceitam os mesmos niveis
            reasoning_effort="low" if model.startswith("mistral-large-4") else None,
        )
    if provider == "openai":
        # Os modelos antigos nao raciocinam e recusam o parametro
        reasons = not model.startswith(("gpt-3", "gpt-4"))
        return MeteredOpenAI(
            model=model,
            api_key=SecretStr(key),
            base_url=OPENAI_URL,
            timeout=_REQUEST_TIMEOUT,
            max_tokens=roomy,
            use_responses_api=True,
            # Sem guardar a conversa na OpenAI; por isso o raciocinio volta cifrado a cada rodada
            store=False,
            include=["reasoning.encrypted_content"] if reasons else None,
            reasoning={"effort": "low"} if reasons else None,
        )
    if provider == "anthropic":
        return MeteredAnthropic(
            model=model,
            api_key=SecretStr(key),
            base_url=ANTHROPIC_URL,
            timeout=_REQUEST_TIMEOUT,
            max_tokens=roomy,
            effort="low",
        )
    if model.removeprefix("models/").startswith(_GOOGLE_WITHOUT_SAMPLING):
        return MeteredChatModel(model=model, google_api_key=key, max_output_tokens=roomy)
    return MeteredChatModel(
        model=model,
        google_api_key=key,
        temperature=resolved.llm_temperature if temperature is None else temperature,
        max_output_tokens=resolved.llm_max_output_tokens,
        top_p=resolved.llm_top_p,
    )


def without_tool_calls(
    llm: BaseChatModel, tools: list[Any]
) -> Runnable[LanguageModelInput, AIMessage] | BaseChatModel:
    """Modelo para escrever a resposta final, depois das ferramentas.

    O Claude recusa um historico com ferramentas se elas nao forem declaradas de novo.
    """
    if isinstance(llm, ChatAnthropic) and tools:
        return llm.bind_tools(tools).bind(tool_choice={"type": "none"})
    return llm
