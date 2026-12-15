"""Configuracoes da aplicacao carregadas via variaveis de ambiente e .env."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import secrets
from typing import Any, Literal

from dotenv import load_dotenv
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR: Path = Path(__file__).resolve().parent.parent
_PLACEHOLDER_API_KEYS: frozenset[str] = frozenset(
    {
        "",
        "sua_chave_aqui",
        "sua-chave-aqui",
        "coloque_sua_chave_aqui",
        "your_api_key",
        "your_api_key_here",
        "your-gemini-api-key",
        "google_api_key",
        "api_key_here",
        "changeme",
        "change_me",
        "replace_me",
        "none",
        "null",
        "undefined",
        "...",
    }
)


def _normalize_optional_secret(raw: Any) -> str | None:
    if raw is None:
        return None
    val = raw.get_secret_value() if isinstance(raw, SecretStr) else str(raw)
    cleaned = val.strip().strip('"').strip("'").strip()
    lowered = cleaned.lower()
    if (
        not cleaned
        or lowered in _PLACEHOLDER_API_KEYS
        or lowered.startswith("sua_")
        or lowered.startswith("your_")
        or (cleaned.startswith("<") and cleaned.endswith(">"))
    ):
        return None
    return cleaned


# Limpa variaveis vazias no shell para nao mascarar valores definidos no .env
for _env_key in (
    "GOOGLE_API_KEY",
    "SECRET_KEY",
    "APP_ENV",
    "ADMIN_EMAIL",
    "ADMIN_PASSWORD",
    "GOOGLE_OAUTH_CLIENT_ID",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "WUZAPI_BASE_URL",
    "WUZAPI_USER_TOKEN",
    "WUZAPI_WEBHOOK_SECRET",
    "WUZAPI_ADMIN_TOKEN",
):
    _shell_val = os.environ.get(_env_key)
    if _shell_val is not None and (
        not _shell_val.strip()
        or (
            _env_key
            in {
                "GOOGLE_API_KEY",
                "GOOGLE_OAUTH_CLIENT_SECRET",
                "WUZAPI_USER_TOKEN",
                "WUZAPI_ADMIN_TOKEN",
            }
            and _normalize_optional_secret(_shell_val) is None
        )
    ):
        os.environ.pop(_env_key, None)

load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)


class Settings(BaseSettings):
    """Parametros validados da aplicacao (segredos ficam encapsulados em SecretStr)."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Aplicacao
    app_name: str = Field(default="AKITEM AI Commerce")
    app_version: str = Field(default="0.1.0")
    app_env: Literal["development", "testing", "production"] = Field(default="development")
    debug: bool = Field(default=True)
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")

    # Seguranca e sessao
    secret_key: SecretStr = Field(
        default_factory=lambda: SecretStr(secrets.token_urlsafe(32))
    )
    session_cookie_name: str = Field(default="akitem_session")
    session_max_age_seconds: int = Field(default=86400, ge=300)
    max_upload_size_mb: int = Field(default=10, ge=1, le=100)
    rate_limit_requests_per_minute: int = Field(default=60, ge=1)

    # Banco operacional (SQLite local, pronto para migrar para PostgreSQL)
    database_url: str = Field(default="sqlite:///./data/akitem.db")

    # Gemini e geracao de texto/embeddings
    google_api_key: SecretStr | None = Field(default=None)
    gemini_llm_model: str = Field(default="gemini-3.5-flash-lite")
    gemini_embedding_model: str = Field(default="models/gemini-embedding-001")
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    llm_max_output_tokens: int = Field(default=2048, ge=64, le=65536)
    llm_top_p: float = Field(default=0.95, gt=0.0, le=1.0)

    # RAG (chunking e recuperacao)
    rag_chunk_size: int = Field(default=1000, ge=100, le=8000)
    rag_chunk_overlap: int = Field(default=200, ge=0, le=4000)
    rag_retriever_k: int = Field(default=4, ge=1, le=20)

    # Memoria de curto prazo do chat (janela deslizante de 10 min)
    chat_memory_ttl_seconds: int = Field(default=600, ge=60, le=7200)
    chat_memory_max_messages: int = Field(default=24, ge=6, le=60)

    # Diretorios de armazenamento
    data_dir: Path = Field(default=Path("./data"))
    documents_dir: Path = Field(default=Path("./data/documents"))
    vector_store_dir: Path = Field(default=Path("./data/vector_store"))
    uploads_dir: Path = Field(default=Path("./data/uploads"))

    @model_validator(mode="after")
    def validate_cross_field_rules(self) -> "Settings":
        """Validate inter-dependent settings and normalize storage paths."""
        if self.rag_chunk_overlap >= self.rag_chunk_size:
            raise ValueError("rag_chunk_overlap must be strictly smaller than rag_chunk_size")

        if self.app_env == "production":
            raw_secret = self.secret_key.get_secret_value()
            if (
                "secret_key" not in self.model_fields_set
                or raw_secret.startswith("change-me")
                or len(raw_secret) < 32
            ):
                raise ValueError(
                    "SECRET_KEY must be explicitly set to a strong random secret (>= 32 chars) in production"
                )
            if self.database_url.strip() == "sqlite:///./data/akitem.db":
                raise ValueError(
                    "DATABASE_URL in production cannot point to the default development SQLite file"
                )

        return self

    def resolve_path(self, path: Path) -> Path:
        """Resolve relative paths against the project root directory."""
        return path if path.is_absolute() else (BASE_DIR / path).resolve()

    @property
    def resolved_data_dir(self) -> Path:
        return self.resolve_path(self.data_dir)

    @property
    def resolved_documents_dir(self) -> Path:
        return self.resolve_path(self.documents_dir)

    @property
    def resolved_vector_store_dir(self) -> Path:
        return self.resolve_path(self.vector_store_dir)

    @property
    def resolved_uploads_dir(self) -> Path:
        return self.resolve_path(self.uploads_dir)

    @property
    def max_upload_size_bytes(self) -> int:
        return self.max_upload_size_mb * 1024 * 1024

    admin_email: str | None = Field(default=None)
    admin_password: SecretStr | None = Field(default=None)

    # Autenticacao 2FA (TOTP), Google Calendar OAuth2 e WhatsApp Wuzapi
    totp_issuer_name: str = Field(default="AKITEM AI Commerce")
    google_oauth_client_id: str | None = Field(default=None)
    google_oauth_client_secret: SecretStr | None = Field(default=None)
    google_oauth_redirect_uri: str | None = Field(default=None)
    google_calendar_timezone: str = Field(default="America/Sao_Paulo")
    wuzapi_base_url: str | None = Field(default=None)
    wuzapi_user_token: SecretStr | None = Field(default=None)
    wuzapi_webhook_secret: SecretStr | None = Field(default=None)
    wuzapi_admin_token: SecretStr | None = Field(default=None)

    @property
    def is_google_oauth_configured(self) -> bool:
        return bool(
            (self.google_oauth_client_id or "").strip()
            and self.google_oauth_client_secret is not None
            and self.google_oauth_client_secret.get_secret_value().strip()
        )

    @field_validator("google_api_key", mode="before")
    @classmethod
    def _clean_google_api_key(cls, value: Any) -> str | None:
        return _normalize_optional_secret(value)

    @property
    def is_gemini_configured(self) -> bool:
        """Return True when GOOGLE_API_KEY is present, non-empty, and not a placeholder."""
        if self.google_api_key is None:
            return False
        return _normalize_optional_secret(self.google_api_key.get_secret_value()) is not None

    def ensure_directories(self) -> None:
        """Ensure runtime storage directories exist on disk."""
        for directory in (
            self.resolved_data_dir,
            self.resolved_documents_dir,
            self.resolved_vector_store_dir,
            self.resolved_uploads_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def get_llm_config(self) -> dict[str, Any]:
        """Return non-secret Gemini LLM generation parameters for LangChain clients."""
        return {
            "model": self.gemini_llm_model,
            "temperature": self.llm_temperature,
            "max_output_tokens": self.llm_max_output_tokens,
            "top_p": self.llm_top_p,
        }

    def get_embedding_config(self) -> dict[str, Any]:
        """Return non-secret Gemini embedding parameters for RAG pipelines."""
        return {
            "model": self.gemini_embedding_model,
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
