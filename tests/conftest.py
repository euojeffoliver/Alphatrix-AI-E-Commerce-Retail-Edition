"""Preparo comum dos testes: cada um roda em uma pasta e um banco so dele."""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path
import socket

import dotenv
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# O .env desta maquina tem acessos reais (WhatsApp, IA, pagamento, banco): nenhum teste pode ler.
# `app.config` o carrega ao ser importado, por isso o bloqueio vem antes
dotenv.load_dotenv = lambda *_args, **_kwargs: False

from app.config import Settings, get_settings  # noqa: E402

Settings.model_config["env_file"] = None
for _name in list(os.environ):
    if _name.upper().startswith((
        ("WUZAPI_", "WHATSAPP_", "META_", "MERCADOPAGO_", "GOOGLE_", "OPENAI_", "ANTHROPIC_", "GROQ_", "OPENROUTER_", "MISTRAL_", "DATABASE_", "REDIS_")
    )):
        del os.environ[_name]
# Partes do sistema leem `get_settings()`; na loja ela e a mesma configuracao da aplicacao
os.environ["SECRET_KEY"] = "chave-so-dos-testes-com-mais-de-32-caracteres"
# Os testes conferem a mensagem logo depois da acao; o intervalo tem os testes dele (test_notice_pace.py)
os.environ["NOTICE_GAP_MIN_SECONDS"] = os.environ["NOTICE_GAP_MAX_SECONDS"] = "0"
get_settings.cache_clear()

from app.agents.chat_service import ChatService  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services import opening_hours, whatsapp_conversation  # noqa: E402
from tests.on_postgres import _store_on_postgres, postgres_model  # noqa: E402, F401
from tests.seed_fixtures import seed_database  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Teste nao fala com servico de verdade, nem com o WhatsApp ligado nesta maquina."""
    real_connect = socket.socket.connect

    def guarded(self: socket.socket, address: object) -> None:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise ConnectionRefusedError(f"Rede bloqueada nos testes: {address}")
        real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, address: 61)


@pytest.fixture(autouse=True)
def _store_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """O resultado nao pode depender da hora em que o teste roda; a loja fechada tem os testes dela."""
    monkeypatch.setattr(opening_hours, "is_open", lambda *_args: True)
    monkeypatch.setattr(opening_hours, "next_open_day", lambda _hours, day: day)


@pytest.fixture(autouse=True)
def _whatsapp_answers_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Os testes conferem a resposta logo depois da mensagem; as esperas tem os testes delas."""
    monkeypatch.setitem(whatsapp_conversation.DEFAULTS, "read_wait", 0)
    monkeypatch.setitem(whatsapp_conversation.DEFAULTS, "typing", False)


@pytest.fixture(autouse=True)
def _customer_said_the_name(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """As conversas ja comecam na pergunta; a loja pedindo o nome tem os testes dela (marca `asks_name`)."""
    if request.node.get_closest_marker("asks_name") is None:
        monkeypatch.setattr(ChatService, "_needs_name", lambda *_args: False)


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    """Um teste que troca as variaveis de ambiente nao pode deixar a configuracao para o proximo."""
    yield
    get_settings.cache_clear()


@pytest.fixture()
def test_settings(tmp_path: Path) -> Settings:
    """Cria configuracoes isoladas sem vazar .env local ou REDIS_URL de ambiente."""
    data_dir = tmp_path / "data"
    return Settings(
        _env_file=None,
        app_env="testing",
        debug=True,
        log_level="INFO",
        database_url=f"sqlite:///{data_dir / 'test_alphatrix.db'}",
        redis_url=None,
        google_api_key=None,
        data_dir=data_dir,
        documents_dir=data_dir / "documents",
        vector_store_dir=data_dir / "vector_store",
        uploads_dir=data_dir / "uploads",
    )


@pytest.fixture()
def test_app(test_settings: Settings) -> FastAPI:
    """A loja montada com as configuracoes de teste."""
    return create_app(settings=test_settings)


@pytest.fixture()
def client(test_app: FastAPI) -> Iterator[TestClient]:
    """Cliente HTTP com a loja ligada."""
    with TestClient(test_app) as test_client:
        yield test_client


@pytest.fixture()
def seeded_client(test_app: FastAPI) -> Iterator[TestClient]:
    """O mesmo, com produtos e contas de exemplo no banco."""
    with TestClient(test_app) as test_client:
        with test_app.state.db_manager.session_factory() as session:
            # Usa exatamente o mesmo Settings (e SECRET_KEY) da app para cifrar os segredos TOTP.
            seed_database(session, settings=test_app.state.settings)
        yield test_client
