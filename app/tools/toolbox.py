"""Transforma funcoes simples nas ferramentas que os agentes de IA conseguem chamar."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from langchain_core.tools import StructuredTool
from pydantic import BaseModel

from app.exceptions import AlphatrixBaseError

logger = logging.getLogger(__name__)


def _run(name: str, function: Callable[..., Any], args: dict[str, Any]) -> dict[str, Any]:
    """Roda a ferramenta. Erro vira resposta para a IA, e nao queda da conversa."""
    try:
        return {"ok": True, "tool": name, "data": function(**args)}
    except AlphatrixBaseError as exc:
        logger.info("Tool %s rejected by business rule: %s", name, exc.message)
        return {"ok": False, "tool": name, "error_code": exc.code, "error": exc.message, "details": exc.details}
    except ValueError as exc:
        return {"ok": False, "tool": name, "error_code": "INVALID_ARGUMENTS", "error": str(exc)}
    except Exception:
        logger.exception("Unexpected error executing tool %s", name)
        return {
            "ok": False,
            "tool": name,
            "error_code": "TOOL_EXECUTION_ERROR",
            "error": "Unable to complete the requested operation safely.",
        }


class Toolbox:
    """Junta as ferramentas de um turno da conversa.

    O formato (`schema`) e quem protege: o que a IA mandar fora dele e descartado antes de
    chegar na funcao. A descricao e o que ela le para decidir quando usar.
    """

    def __init__(self) -> None:
        self.tools: list[StructuredTool] = []

    def tool(self, name: str, schema: type[BaseModel], description: str) -> Callable[[Any], Any]:
        def register(function: Callable[..., Any]) -> Callable[..., Any]:
            def call(**args: Any) -> str:
                return json.dumps(_run(name, function, args), ensure_ascii=False)

            self.tools.append(
                StructuredTool.from_function(func=call, name=name, description=description, args_schema=schema)
            )
            return function

        return register
