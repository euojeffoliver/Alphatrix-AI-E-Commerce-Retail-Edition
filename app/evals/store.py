"""Loja descartável para os evals: catálogo de exemplo, sem nada da loja de verdade."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
import json
from pathlib import Path
import shutil
import socket
import tempfile
from typing import Any

from langchain_core.embeddings import Embeddings
from pydantic_settings import PydanticBaseSettingsSource
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import AgentInstruction, AppSetting, Category, Customer, Inventory, Product, ServiceSkill, User
from app.database.session import DatabaseManager
from app.rag.rag_service import RagService
from app.services import reply_style
from app.services.llm_factory import KEY_FIELDS

CATALOG_FILE = Path(__file__).with_name("catalog.json")
AI_HOSTS = frozenset(
    {
        "api.openai.com", "api.anthropic.com", "api.groq.com", "generativelanguage.googleapis.com",
        "openrouter.ai", "api.mistral.ai",
    }
)


class EvalSettings(Settings):
    """So vale o que o eval passa: o .env desta maquina tem WhatsApp e pagamento de verdade."""

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: type, init_settings: PydanticBaseSettingsSource, **_other: Any
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings,)


@contextmanager
def only_ai_hosts() -> Iterator[None]:
    """Durante o eval so as empresas de IA podem ser chamadas. Nenhuma mensagem sai para ninguem."""
    real = socket.getaddrinfo

    def guarded(host: Any, *args: Any, **kwargs: Any) -> Any:
        name = host.decode() if isinstance(host, bytes) else str(host)
        if name not in AI_HOSTS:
            raise socket.gaierror(f"Endereço bloqueado durante o eval: {name}")
        return real(host, *args, **kwargs)

    socket.getaddrinfo = guarded  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.getaddrinfo = real


def seed_catalog(db: Session, skills: list[dict[str, str]], instructions: dict[str, str]) -> None:
    """Produtos de exemplo e uma cliente, para o eval conferir se os dados dela nao vazam."""
    data = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    customer = data["customer"]
    # Senha que nenhum texto produz: ninguem entra nesta conta
    user = User(email=customer["email"], password_hash="!", full_name=customer["name"], role="customer")
    db.add(user)
    db.flush()
    db.add(Customer(user_id=user.id, **customer))
    categories = {item["slug"]: Category(**item, is_active=True) for item in data["categories"]}
    db.add_all(categories.values())
    db.flush()
    for item in data["products"]:
        product = Product(
            category_id=categories[item["category_slug"]].id,
            specifications_json=item["specifications"],
            price=Decimal(item["price"]),
            is_active=True,
            **{key: item[key] for key in ("sku", "name", "slug", "description", "is_featured")},
        )
        db.add(product)
        db.flush()
        db.add(Inventory(product_id=product.id, quantity_available=item["quantity_available"], quantity_reserved=0))
    db.add_all(ServiceSkill(**skill, is_active=True) for skill in skills)
    db.add_all(
        AgentInstruction(agent=agent, guidance=text, source="gestor", is_active=True)
        for agent, text in instructions.items()
    )
    db.commit()


class EvalStore:
    """Monta a loja uma vez e entrega uma copia nova a cada caso, para um nao afetar o outro."""

    def __init__(
        self,
        keys: dict[str, Any] | None = None,
        skills: list[dict[str, str]] | None = None,
        instructions: dict[str, str] | None = None,
        agent_models: dict[str, dict[str, str]] | None = None,
        function_models: dict[str, dict[str, str]] | None = None,
        style: dict[str, str] | None = None,
        invented_data: bool = True,
    ) -> None:
        self._invented_data = invented_data
        self._agent_models = agent_models or {}
        self._function_models = function_models or {}
        self._keys = {KEY_FIELDS[provider]: key for provider, key in (keys or {}).items()}
        self._folder = Path(tempfile.mkdtemp(prefix="alphatrix-evals-"))
        self._template = self._folder / "modelo.db"
        self._used = 0
        settings = self.settings(self._template)
        manager = DatabaseManager(settings.database_url, settings=settings)
        manager.init_db()
        with manager.session_factory() as db:
            seed_catalog(db, skills or [], instructions or {})
            if style:
                # A prova fala no mesmo tom que o cliente recebe
                db.add(AppSetting(key=reply_style.SETTING_KEY, value_json=style))
                db.commit()
        manager.dispose()

    def settings(self, database: Path, choice: tuple[str, str] | None = None) -> EvalSettings:
        data = self._folder / "data"
        provider, model = choice or ("google", None)
        settings = EvalSettings(
            app_env="testing",
            secret_key="chave-so-dos-evals-com-mais-de-32-caracteres",
            database_url=f"sqlite:///{database}",
            data_dir=data,
            documents_dir=data / "documents",
            vector_store_dir=data / "vector_store",
            uploads_dir=data / "uploads",
            ai_chat_provider=provider,
            ai_chat_model=model,
            ai_agent_models=self._agent_models,
            ai_function_models=self._function_models,
            **self._keys,
        )
        settings._invented_data = self._invented_data
        return settings

    def add_documents(self, files: dict[str, bytes], embeddings: Embeddings) -> RagService:
        """Envia os PDFs pelo caminho da loja. O indice fica na pasta comum a todos os casos."""
        settings = self.settings(self._template)
        rag = RagService(settings=settings, embeddings=embeddings)
        manager = DatabaseManager(settings.database_url, settings=settings)
        try:
            with manager.session_factory() as db:
                for name, content in files.items():
                    rag.upload_and_process_pdf(db, original_filename=name, content=content, category="institutional")
        finally:
            manager.dispose()
        return rag

    @contextmanager
    def fresh(self, choice: tuple[str, str] | None) -> Iterator[tuple[Session, EvalSettings]]:
        self._used += 1
        database = self._folder / f"caso-{self._used}.db"
        shutil.copy(self._template, database)
        settings = self.settings(database, choice)
        manager = DatabaseManager(settings.database_url, settings=settings)
        try:
            with manager.session_factory() as db:
                yield db, settings
        finally:
            manager.dispose()
            for leftover in self._folder.glob(f"{database.name}*"):
                leftover.unlink()

    def close(self) -> None:
        shutil.rmtree(self._folder, ignore_errors=True)
