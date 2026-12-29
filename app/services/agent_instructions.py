"""Instrucoes de cada agente: um arquivo .md com uma parte que a loja melhora e outra travada.

O arquivo do projeto e o original. O texto publicado pela loja fica no banco, porque o servidor e refeito a cada
atualizacao, e so substitui a secao "Jeito de atender". Ferramentas, seguranca e formato nunca saem do arquivo.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Final

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database.base import as_utc
from app.database.models import AgentInstruction, User
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.services.service_skills import check_store_text

FOLDER: Final = Path(__file__).resolve().parent.parent / "agents" / "instructions"
# Trocas, recebimento e vagas seguem passos no codigo: la um .md nao mudaria a resposta
FILES: Final[dict[str, str]] = {
    "orchestrator": "triagem",
    "sales": "vendas",
    "product": "produto",
    "inventory": "estoque",
    "operation_info": "informacoes_da_operacao",
}
MAX_CHARS: Final = 3000
VERSIONS_SHOWN: Final = 10
_EDITABLE, _LOCKED = "## Jeito de atender\n", "## Regras fixas\n"
_MARK = re.compile(r"\{\{.*?\}\}")
_AGENT_ID = re.compile(r'"([a-z_]+)":')


@dataclass(frozen=True)
class Instructions:
    """O arquivo separado em partes."""

    intro: str
    guidance: str
    locked: str


@lru_cache
def original(agent: str) -> Instructions:
    text = (FOLDER / f"{FILES[agent]}.md").read_text(encoding="utf-8")
    head, rest = text.split(_EDITABLE)
    guidance, locked = rest.split(_LOCKED)
    return Instructions(head.split("\n", 1)[1].strip(), guidance.strip(), locked.strip())


def published(db: Session | None) -> dict[str, str]:
    """Jeito de atender em uso em cada agente que a loja mudou."""
    if db is None:
        return {}
    rows = db.execute(
        select(AgentInstruction.agent, AgentInstruction.guidance).where(AgentInstruction.is_active.is_(True))
    )
    return {agent: guidance for agent, guidance in rows if agent in FILES}


def _fill(text: str, values: Mapping[str, str]) -> str:
    for name, value in values.items():
        text = text.replace("{{" + name + "}}", value)
    return text


def prompt(agent: str, changed: Mapping[str, str], values: Mapping[str, str] | None = None) -> str:
    """Texto que o modelo recebe. As regras fixas vem por ultimo e valem mais."""
    parts = original(agent)
    return _fill(
        f"{parts.intro}\n\n"
        f"JEITO DE ATENDER:\n{changed.get(agent, parts.guidance)}\n\n"
        f"REGRAS FIXAS (valem mais que o jeito de atender):\n{parts.locked}",
        values or {},
    )


def clean(agent: str, text: str) -> str:
    """Confere um jeito de atender novo, escrito pela loja ou sugerido pela IA."""
    if agent not in FILES:
        raise DomainValidationError("Este agente não tem texto editável.")
    cleaned = text.strip()
    if not 20 <= len(cleaned) <= MAX_CHARS:
        raise DomainValidationError(f"O texto precisa ter de 20 a {MAX_CHARS} letras.")
    if re.search(r"^\s*#", cleaned, re.MULTILINE):
        raise DomainValidationError("Escreva sem títulos com #.")
    if set(_MARK.findall(cleaned)) - set(_MARK.findall(original(agent).guidance)):
        raise DomainValidationError("O texto tem um campo entre chaves que não existe.")
    check_store_text(cleaned)
    if agent == "orchestrator":
        # A triagem escolhe pelo nome: sem a linha de um agente, os clientes dele iriam para o lugar errado
        needed = set(_AGENT_ID.findall(original(agent).guidance))
        if set(_AGENT_ID.findall(cleaned)) != needed:
            raise DomainValidationError(f"A triagem precisa de uma linha para cada agente: {', '.join(sorted(needed))}.")
    return cleaned


def history(db: Session, agent: str) -> list[AgentInstruction]:
    return list(
        db.scalars(select(AgentInstruction).where(AgentInstruction.agent == agent).order_by(AgentInstruction.id.desc()))
    )


def overview(db: Session) -> dict[str, Any]:
    """Tudo o que a IA le, para o Modo avancado."""
    changed = published(db)
    return {
        "agents": [
            {
                "id": agent,
                "current": changed.get(agent, original(agent).guidance),
                "original": original(agent).guidance,
                "intro": original(agent).intro,
                "locked": original(agent).locked,
                "changed": agent in changed,
                "versions": [
                    {
                        "id": version.id, "source": version.source, "is_active": version.is_active,
                        "guidance": version.guidance, "created_at": as_utc(version.created_at).isoformat(),
                    }
                    for version in history(db, agent)[:VERSIONS_SHOWN]
                ],
            }
            for agent in FILES
        ],
        "max_chars": MAX_CHARS,
    }


def _turn_off(db: Session, agent: str) -> None:
    db.execute(
        update(AgentInstruction)
        .where(AgentInstruction.agent == agent, AgentInstruction.is_active.is_(True))
        .values(is_active=False)
    )


def publish(
    db: Session, agent: str, text: str, *, source: str = "gestor", actor: User | None = None
) -> AgentInstruction:
    """Guarda como versao nova e coloca em uso. As anteriores continuam na historia."""
    cleaned = clean(agent, text)
    _turn_off(db, agent)
    version = AgentInstruction(
        agent=agent, guidance=cleaned, source=source, is_active=True, created_by_user_id=actor.id if actor else None
    )
    db.add(version)
    db.flush()
    return version


def go_back(db: Session, agent: str, version_id: int | None = None) -> None:
    """Volta para uma versao guardada ou, sem numero, para o arquivo original."""
    if version_id is None:
        _turn_off(db, agent)
        return
    version = db.get(AgentInstruction, version_id)
    if version is None or version.agent != agent:
        raise ResourceNotFoundError("Esta versão não existe mais. Atualize a página.")
    clean(agent, version.guidance)
    _turn_off(db, agent)
    version.is_active = True
    db.flush()
