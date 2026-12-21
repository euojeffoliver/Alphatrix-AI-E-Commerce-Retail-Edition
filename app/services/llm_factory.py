"""Fabrica de clientes Gemini configurada exclusivamente via variaveis de ambiente."""

from __future__ import annotations

from langchain_google_genai import ChatGoogleGenerativeAI

from app.config import Settings, get_settings
from app.exceptions import (
    AlphatrixBaseError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
)
from app.logging_config import redact_sensitive_text


def classify_gemini_error(
    exc: Exception,
    *,
    context: str = "Gemini",
    model_name: str | None = None,
) -> AlphatrixBaseError:
    """Translate raw Gemini/LangChain SDK exceptions into explicit user-facing API errors."""
    if isinstance(exc, (ConfigurationError, DomainValidationError, ExternalServiceError)):
        return exc

    safe_reason = redact_sensitive_text(str(exc)).strip() or type(exc).__name__
    lowered = safe_reason.lower()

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
    model: str | None = None,
    temperature: float | None = None,
    max_output_tokens: int | None = None,
    top_p: float | None = None,
) -> ChatGoogleGenerativeAI:
    """Instantiate a configured ChatGoogleGenerativeAI model.

    API credentials are read exclusively from the GOOGLE_API_KEY environment variable
    via `Settings`. Generation parameters can be overridden per pipeline or agent.
    """
    resolved = settings or get_settings()
    if not resolved.is_gemini_configured or resolved.google_api_key is None:
        raise ConfigurationError(
            "Erro de API KEY: GOOGLE_API_KEY is not configured. Set GOOGLE_API_KEY in your .env file to invoke Gemini.",
            details={"env_var": "GOOGLE_API_KEY"},
        )

    return ChatGoogleGenerativeAI(
        model=model or resolved.gemini_llm_model,
        google_api_key=resolved.google_api_key.get_secret_value(),
        temperature=resolved.llm_temperature if temperature is None else temperature,
        max_output_tokens=(
            resolved.llm_max_output_tokens
            if max_output_tokens is None
            else max_output_tokens
        ),
        top_p=resolved.llm_top_p if top_p is None else top_p,
    )
