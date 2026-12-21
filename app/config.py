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
    "MERCADOPAGO_CLIENT_ID",
    "MERCADOPAGO_CLIENT_SECRET",
    "MERCADOPAGO_WEBHOOK_SECRET",
    "WUZAPI_BASE_URL",
    "WUZAPI_USER_TOKEN",
    "WUZAPI_WEBHOOK_SECRET",
    "WUZAPI_ADMIN_TOKEN",
    "REDIS_URL",
    "S3_ENDPOINT_URL",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
):
    _shell_val = os.environ.get(_env_key)
    if _shell_val is not None and (
        not _shell_val.strip()
        or (
            _env_key
            in {
                "GOOGLE_API_KEY",
                "GOOGLE_OAUTH_CLIENT_SECRET",
                "MERCADOPAGO_CLIENT_SECRET",
                "MERCADOPAGO_WEBHOOK_SECRET",
                "WUZAPI_USER_TOKEN",
                "WUZAPI_ADMIN_TOKEN",
                "S3_ACCESS_KEY",
                "S3_SECRET_KEY",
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
    app_name: str = Field(default="ALPHATRIX AI Commerce")
    app_version: str = Field(default="0.1.0")
    app_env: Literal["development", "testing", "production"] = Field(default="development")
    debug: bool = Field(default=True)
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8000, ge=1, le=65535)
    app_domain: str | None = Field(default=None)
    trusted_proxy_headers: bool = Field(default=False)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")

    # Seguranca e sessao
    secret_key: SecretStr = Field(
        default_factory=lambda: SecretStr(secrets.token_urlsafe(32))
    )
    session_cookie_name: str = Field(default="alphatrix_session")
    session_max_age_seconds: int = Field(default=86400, ge=300)
    max_upload_size_mb: int = Field(default=10, ge=1, le=100)
    rate_limit_requests_per_minute: int = Field(default=60, ge=1)

    # Banco operacional e cache distribuido (SQLite em dev local; PostgreSQL + Redis em producao)
    database_url: str = Field(default="sqlite:///./data/alphatrix.db")
    redis_url: str | None = Field(default=None)

    # Object Storage compativel com S3 (local em dev; MinIO / S3 / R2 em producao)
    storage_backend: Literal["local", "s3"] = Field(default="local")
    s3_endpoint_url: str | None = Field(default=None)
    s3_bucket: str = Field(default="alphatrix-retail")
    s3_region: str = Field(default="us-east-1")
    s3_access_key: SecretStr | None = Field(default=None)
    s3_secret_key: SecretStr | None = Field(default=None)
    s3_public_base_url: str | None = Field(default=None)
    default_store_name: str = Field(default="ALPHATRIX")

    # Gemini e geracao de texto/embeddings/imagem (Nano Banana)
    google_api_key: SecretStr | None = Field(default=None)
    gemini_llm_model: str = Field(default="gemini-3.5-flash-lite")
    gemini_embedding_model: str = Field(default="models/gemini-embedding-001")
    gemini_image_model: str = Field(default="gemini-2.5-flash-image")
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    llm_max_output_tokens: int = Field(default=2048, ge=64, le=65536)
    llm_top_p: float = Field(default=0.95, gt=0.0, le=1.0)

    # Worker assincrono e fila Redis
    worker_mode: Literal["auto", "inline", "redis"] = Field(default="auto")
    worker_inline_fallback: bool = Field(default=True)
    worker_heartbeat_ttl_seconds: int = Field(default=60, ge=10, le=600)
    auto_create_schema: bool | None = Field(default=None)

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
            db_url = self.database_url.strip()
            if (
                db_url in {"sqlite://", "sqlite:///:memory:", "sqlite:///./data/alphatrix.db", "sqlite:///./data/akitem.db"}
                or db_url.startswith("sqlite:///./")
            ):
                raise ValueError(
                    "DATABASE_URL in production cannot point to a relative or in-memory development SQLite database"
                )
            if self.worker_mode == "redis" or self.storage_backend == "s3":
                if db_url.startswith("sqlite:"):
                    raise ValueError(
                        "DATABASE_URL in multi-worker/S3 production must use PostgreSQL, not SQLite"
                    )
            if self.worker_mode == "redis" and not (self.redis_url and self.redis_url.strip()):
                raise ValueError(
                    "REDIS_URL must be configured when WORKER_MODE=redis in production"
                )
            if self.storage_backend == "s3" and (
                not self.s3_access_key or not self.s3_secret_key
            ):
                raise ValueError(
                    "S3_ACCESS_KEY and S3_SECRET_KEY must be configured when STORAGE_BACKEND=s3 in production"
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
    totp_issuer_name: str = Field(default="ALPHATRIX AI Commerce")
    google_oauth_client_id: str | None = Field(default=None)
    google_oauth_client_secret: SecretStr | None = Field(default=None)
    google_oauth_redirect_uri: str | None = Field(default=None)
    google_calendar_timezone: str = Field(default="America/Sao_Paulo")
    mercadopago_client_id: str | None = Field(default=None)
    mercadopago_client_secret: SecretStr | None = Field(default=None)
    mercadopago_redirect_uri: str | None = Field(default=None)
    mercadopago_webhook_secret: SecretStr | None = Field(default=None)
    mercadopago_platform_id: str = Field(default="mp")
    mercadopago_sandbox_mode: bool = Field(default=True)
    wuzapi_base_url: str | None = Field(default=None)
    wuzapi_user_token: SecretStr | None = Field(default=None)
    wuzapi_webhook_secret: SecretStr | None = Field(default=None)
    wuzapi_admin_token: SecretStr | None = Field(default=None)

    # Canais Multicanal: Meta WhatsApp Cloud API (prioritario), Evolution API (opcional), Instagram (contrato)
    whatsapp_provider: Literal["wuzapi", "meta_cloud", "evolution"] = Field(default="wuzapi")
    meta_whatsapp_token: SecretStr | None = Field(default=None)
    meta_whatsapp_phone_number_id: str | None = Field(default=None)
    meta_whatsapp_app_secret: SecretStr | None = Field(default=None)
    meta_whatsapp_verify_token: SecretStr | None = Field(default=None)
    meta_graph_api_version: str = Field(default="v21.0")
    evolution_base_url: str | None = Field(default=None)
    evolution_api_key: SecretStr | None = Field(default=None)
    evolution_instance: str | None = Field(default=None)
    evolution_webhook_secret: SecretStr | None = Field(default=None)
    instagram_app_secret: SecretStr | None = Field(default=None)
    instagram_verify_token: SecretStr | None = Field(default=None)

    # Observabilidade opcional (Sentry / OpenTelemetry)
    sentry_dsn: SecretStr | None = Field(default=None)
    otel_enabled: bool = Field(default=False)
    otel_service_name: str = Field(default="alphatrix-retail")
    otel_exporter_otlp_endpoint: str | None = Field(default=None)

    @property
    def is_google_oauth_configured(self) -> bool:
        return bool(
            (self.google_oauth_client_id or "").strip()
            and self.google_oauth_client_secret is not None
            and self.google_oauth_client_secret.get_secret_value().strip()
        )

    @property
    def is_mercadopago_oauth_configured(self) -> bool:
        return bool(
            (self.mercadopago_client_id or "").strip()
            and self.mercadopago_client_secret is not None
            and self.mercadopago_client_secret.get_secret_value().strip()
        )

    @field_validator(
        "google_api_key",
        "s3_access_key",
        "s3_secret_key",
        "mercadopago_client_secret",
        "mercadopago_webhook_secret",
        "meta_whatsapp_token",
        "meta_whatsapp_app_secret",
        "meta_whatsapp_verify_token",
        "evolution_api_key",
        "evolution_webhook_secret",
        "instagram_app_secret",
        "instagram_verify_token",
        "sentry_dsn",
        mode="before",
    )
    @classmethod
    def _clean_google_api_key(cls, value: Any) -> str | None:
        return _normalize_optional_secret(value)

    @field_validator(
        "redis_url",
        "s3_endpoint_url",
        "s3_public_base_url",
        "mercadopago_redirect_uri",
        "evolution_base_url",
        "otel_exporter_otlp_endpoint",
        mode="before",
    )
    @classmethod
    def _clean_optional_url(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().strip('"').strip("'").strip()
        return cleaned or None

    @property
    def is_redis_configured(self) -> bool:
        return bool(self.redis_url)

    @property
    def is_s3_configured(self) -> bool:
        return (
            self.storage_backend == "s3"
            and bool(self.s3_bucket.strip())
            and self.s3_access_key is not None
            and self.s3_secret_key is not None
        )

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
