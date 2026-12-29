"""Configuracoes da aplicacao carregadas via variaveis de ambiente e .env."""

from __future__ import annotations

from functools import lru_cache
import os
from pathlib import Path
import secrets
from typing import Any, Literal

from cryptography.fernet import Fernet
from dotenv import load_dotenv
from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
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
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GROQ_API_KEY",
    "OPENROUTER_API_KEY",
    "MISTRAL_API_KEY",
    "SECRET_KEY",
    "APP_ENV",
    "ADMIN_EMAIL",
    "ADMIN_PASSWORD",
    "ADMIN_SETUP_CODE",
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
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "GROQ_API_KEY",
                "OPENROUTER_API_KEY",
                "MISTRAL_API_KEY",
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
    """Configuracoes do .env. Senhas e chaves ficam em SecretStr, para nao aparecer em log."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Chaves de IA vindas do ambiente, para voltar a elas se a do painel for removida
    _env_ai_keys: dict[str, SecretStr | None] = PrivateAttr(default_factory=dict)
    # So os evals ligam: ali a conversa e inventada e pode ir para um modelo que guarda os dados
    _invented_data: bool = PrivateAttr(default=False)

    # Aplicacao
    app_name: str = Field(default="ALPHATRIX AI Commerce")
    app_version: str = Field(default="0.1.0")
    app_env: Literal["development", "testing", "production"] = Field(default="development")
    debug: bool = Field(default=True)
    host: str = Field(default="127.0.0.1")
    port: int = Field(default=8000, ge=1, le=65535)
    app_domain: str | None = Field(default=None)
    # URL publica HTTPS (ex.: tunel) usada no retorno e no webhook do Mercado Pago fora de producao
    public_base_url: str | None = Field(default=None, pattern=r"^https://[^/\s]+/?$")
    trusted_proxy_headers: bool = Field(default=False)
    # Espera sorteada entre um aviso automatico e o proximo no WhatsApp, em segundos. Maximo 0 envia na hora
    notice_gap_min_seconds: float = Field(default=20, ge=0, le=3600)
    notice_gap_max_seconds: float = Field(default=40, ge=0, le=3600)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(default="INFO")

    # Seguranca e sessao
    secret_key: SecretStr = Field(
        default_factory=lambda: SecretStr(secrets.token_urlsafe(32))
    )
    # Chaves Fernet dos segredos gravados no banco, uma por linha: a primeira cifra, as demais so leem.
    # Em producao use o arquivo (Docker secret), fora do .env e do banco
    data_encryption_keys: SecretStr | None = Field(default=None)
    data_encryption_keys_file: Path | None = Field(default=None)
    session_cookie_name: str = Field(default="alphatrix_session")
    session_max_age_seconds: int = Field(default=86400, ge=300)
    max_upload_size_mb: int = Field(default=10, ge=1, le=100)
    rate_limit_requests_per_minute: int = Field(default=60, ge=1)

    # SQLite e memoria no computador; PostgreSQL e Redis em producao
    database_url: str = Field(default="sqlite:///./data/alphatrix.db")
    redis_url: str | None = Field(default=None)

    # Fotos: disco do servidor, ou um bucket S3 de fora quando ha mais de um servidor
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
    # Outros provedores de IA. O painel (Configuracoes > IA) grava as chaves cifradas e as escolhas no
    # banco, e elas valem sobre estes campos. Sem escolha, a conversa usa o Google.
    openai_api_key: SecretStr | None = Field(default=None)
    anthropic_api_key: SecretStr | None = Field(default=None)
    # Groq, OpenRouter e Mistral servem a conversa por uma API compativel com a da OpenAI; nao geram imagem
    groq_api_key: SecretStr | None = Field(default=None)
    openrouter_api_key: SecretStr | None = Field(default=None)
    mistral_api_key: SecretStr | None = Field(default=None)
    ai_chat_provider: Literal["google", "openai", "anthropic", "groq", "openrouter", "mistral"] = Field(default="google")
    ai_chat_model: str | None = Field(default=None)
    ai_agent_models: dict[str, dict[str, str]] = Field(default_factory=dict)
    ai_image_provider: Literal["google", "openai"] = Field(default="google")
    ai_image_model: str | None = Field(default=None)
    # Pesquisa na internet, audios e leitura de PDFs: funcao -> {provider, model}
    ai_function_models: dict[str, dict[str, str]] = Field(default_factory=dict)

    # Backup automatico diario: quantos guardar (0 desliga)
    backup_keep_days: int = Field(default=14, ge=0, le=365)

    # Copia do backup fora do servidor, em um bucket S3 so deste cliente. A chave cifra tudo antes do envio
    offsite_backup_endpoint_url: str | None = Field(default=None)
    offsite_backup_region: str = Field(default="auto")
    offsite_backup_bucket: str | None = Field(default=None)
    offsite_backup_access_key: SecretStr | None = Field(default=None)
    offsite_backup_secret_key: SecretStr | None = Field(default=None)
    offsite_backup_key: SecretStr | None = Field(default=None)
    offsite_backup_keep: int = Field(default=30, ge=0, le=3650)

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
        """Regras que dependem de mais de um campo, como o que e obrigatorio em producao."""
        if self.rag_chunk_overlap >= self.rag_chunk_size:
            raise ValueError("RAG_CHUNK_OVERLAP precisa ser menor que RAG_CHUNK_SIZE.")
        if self.notice_gap_min_seconds > self.notice_gap_max_seconds:
            raise ValueError("NOTICE_GAP_MIN_SECONDS não pode ser maior que NOTICE_GAP_MAX_SECONDS.")

        if self.data_encryption_keys_file is not None:
            # Falha ao subir em vez de gravar com a chave errada
            key_path = self.resolve_path(self.data_encryption_keys_file)
            try:
                self.data_encryption_keys = SecretStr(key_path.read_text(encoding="utf-8"))
            except OSError as exc:
                raise ValueError(f"Não foi possível ler DATA_ENCRYPTION_KEYS_FILE: {key_path}") from exc
        if self.data_encryption_keys is not None:
            keys = self.data_encryption_key_list
            if not keys:
                raise ValueError("DATA_ENCRYPTION_KEYS precisa ter ao menos uma chave.")
            for key in keys:
                try:
                    Fernet(key)
                except ValueError:
                    # Sem encadear a excecao: ela poderia levar a chave para o log
                    raise ValueError("DATA_ENCRYPTION_KEYS tem uma chave Fernet inválida.") from None

        if self.app_env == "production":
            raw_secret = self.secret_key.get_secret_value()
            if (
                "secret_key" not in self.model_fields_set
                or raw_secret.startswith("change-me")
                or len(raw_secret) < 32
            ):
                raise ValueError(
                    "Em produção, defina SECRET_KEY com um segredo aleatório de 32 caracteres ou mais."
                )
            db_url = self.database_url.strip()
            if (
                db_url in {"sqlite://", "sqlite:///:memory:", "sqlite:///./data/alphatrix.db"}
                or db_url.startswith("sqlite:///./")
            ):
                raise ValueError(
                    "Em produção, DATABASE_URL não pode ser o SQLite de desenvolvimento nem um banco em memória."
                )
            if self.worker_mode == "redis" or self.storage_backend == "s3":
                if db_url.startswith("sqlite:"):
                    raise ValueError(
                        "Em produção com vários processos ou S3, DATABASE_URL precisa ser PostgreSQL."
                    )
            if self.worker_mode == "redis" and not (self.redis_url and self.redis_url.strip()):
                raise ValueError(
                    "Em produção com WORKER_MODE=redis, configure REDIS_URL."
                )
            if self.storage_backend == "s3" and (
                not self.s3_access_key or not self.s3_secret_key
            ):
                raise ValueError(
                    "Em produção com STORAGE_BACKEND=s3, configure S3_ACCESS_KEY e S3_SECRET_KEY."
                )

        return self

    @property
    def data_encryption_key_list(self) -> list[str]:
        """Chaves de criptografia em repouso, da mais nova para a mais antiga."""
        if self.data_encryption_keys is None:
            return []
        return self.data_encryption_keys.get_secret_value().replace(",", " ").split()

    def resolve_path(self, path: Path) -> Path:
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
    # Prova de que quem cria o primeiro ADM e quem instalou a loja
    admin_setup_code: SecretStr | None = Field(default=None)

    @property
    def setup_code(self) -> str:
        """Codigo so com letras e numeros: tracos, espacos e minusculas nao importam."""
        raw = self.admin_setup_code.get_secret_value() if self.admin_setup_code else ""
        return "".join(ch for ch in raw.upper() if ch.isalnum())

    @property
    def admin_setup_code_required(self) -> bool:
        """So uma copia local, sem endereco publico, dispensa o codigo."""
        return self.app_env == "production" or bool(self.public_base_url) or bool(self.setup_code)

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
    # None = o formulario de token fecha sozinho quando a loja passa a usar OAuth
    mercadopago_manual_token_enabled: bool | None = Field(default=None)
    mercadopago_order_ttl_minutes: int = Field(default=60, ge=30, le=10080)
    wuzapi_base_url: str | None = Field(default=None)
    wuzapi_user_token: SecretStr | None = Field(default=None)
    wuzapi_webhook_secret: SecretStr | None = Field(default=None)
    wuzapi_admin_token: SecretStr | None = Field(default=None)

    # Canais: API oficial do WhatsApp, Evolution (opcional) e Instagram
    whatsapp_provider: Literal["wuzapi", "meta_cloud", "evolution"] = Field(default="wuzapi")
    meta_whatsapp_token: SecretStr | None = Field(default=None)
    meta_whatsapp_phone_number_id: str | None = Field(default=None)
    meta_whatsapp_app_secret: SecretStr | None = Field(default=None)
    meta_whatsapp_verify_token: SecretStr | None = Field(default=None)
    meta_graph_api_version: str = Field(default="v27.0")
    evolution_base_url: str | None = Field(default=None)
    evolution_api_key: SecretStr | None = Field(default=None)
    evolution_instance: str | None = Field(default=None)
    evolution_webhook_secret: SecretStr | None = Field(default=None)
    instagram_app_secret: SecretStr | None = Field(default=None)
    instagram_verify_token: SecretStr | None = Field(default=None)

    # Dono da loja: recebe os alertas de conta recebedora. So muda no servidor, nunca pelo Admin
    payment_owner_email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    payment_owner_whatsapp: str | None = Field(default=None)
    smtp_host: str | None = Field(default=None)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl"] = Field(default="starttls")
    smtp_username: str | None = Field(default=None)
    smtp_password: SecretStr | None = Field(default=None)
    smtp_from: str | None = Field(default=None)

    # Sentry e OpenTelemetry, opcionais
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

    @property
    def offsite_backup_problems(self) -> list[str]:
        """O que falta para a copia externa sair. Nao derruba a loja: o painel mostra."""
        fields = ("offsite_backup_bucket", "offsite_backup_access_key", "offsite_backup_secret_key", "offsite_backup_key")
        problems = [name.upper() for name in fields if not getattr(self, name)]
        if self.offsite_backup_key is not None:
            try:
                Fernet(self.offsite_backup_key.get_secret_value())
            except ValueError:
                problems.append("OFFSITE_BACKUP_KEY (valor inválido)")
        if self.backup_keep_days <= 0:
            problems.append("BACKUP_KEEP_DAYS (está em 0)")
        return problems

    @property
    def offsite_backup_status(self) -> Literal["off", "incomplete", "on"]:
        # A chave nasce com a instalacao; sozinha nao quer dizer que alguem tentou ligar
        if not (self.offsite_backup_bucket or self.offsite_backup_access_key or self.offsite_backup_secret_key):
            return "off"
        return "incomplete" if self.offsite_backup_problems else "on"

    @property
    def is_owner_email_configured(self) -> bool:
        return bool(self.payment_owner_email and self.smtp_host and (self.smtp_from or self.smtp_username))

    @field_validator(
        "data_encryption_keys",
        "smtp_password",
        "google_api_key",
        "openai_api_key",
        "anthropic_api_key",
        "groq_api_key",
        "openrouter_api_key",
        "mistral_api_key",
        "s3_access_key",
        "s3_secret_key",
        "offsite_backup_access_key",
        "offsite_backup_secret_key",
        "offsite_backup_key",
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
        "data_encryption_keys_file",
        "mercadopago_manual_token_enabled",
        "payment_owner_email",
        "payment_owner_whatsapp",
        "smtp_host",
        "smtp_username",
        "smtp_from",
        "public_base_url",
        "redis_url",
        "s3_endpoint_url",
        "s3_public_base_url",
        "offsite_backup_endpoint_url",
        "offsite_backup_bucket",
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
        if self.google_api_key is None:
            return False
        return _normalize_optional_secret(self.google_api_key.get_secret_value()) is not None

    def ensure_directories(self) -> None:
        for directory in (
            self.resolved_data_dir,
            self.resolved_documents_dir,
            self.resolved_vector_store_dir,
            self.resolved_uploads_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
