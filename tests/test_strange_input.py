"""Dados sem sentido em todas as rotas da API. A loja pode recusar, mas nunca quebrar."""

from __future__ import annotations

import json
import random
from typing import Any
from urllib.parse import quote

from fastapi.testclient import TestClient
import pytest

from tests.seed_fixtures import login_admin_with_2fa

TEXTS = ["", "0", "-1", "9" * 23, "nan", "' OR 1=1--", "../../etc/passwd", "\x00", "<script>", "ação", "a" * 5000, "2026-02-31"]
VALUES: list[Any] = [None, 0, -1, 10**30, 1e308, True, [], {}, {"$ne": None}, "\ud83d", *TEXTS]
VALID = ["teste", "11999990000", "ana@alphatrix.local", "123456", "01001-000", "2026-12-30", "approved"]
# Sairiam da conta ou fechariam a porta no meio do teste
LEAVES_THE_PANEL = ("/logout", "/lock")


def _body(schema: dict[str, Any], known: dict[str, Any], rnd: random.Random) -> Any:
    """Monta um corpo quase certo: parte dos campos vem no formato pedido, parte vem com lixo."""
    if "$ref" in schema:
        schema = known[schema["$ref"].rsplit("/", 1)[-1]]
    if "anyOf" in schema:
        return _body(rnd.choice(schema["anyOf"]), known, rnd)
    if rnd.random() < 0.3:
        return rnd.choice(VALUES)
    if "properties" in schema:
        return {name: _body(field, known, rnd) for name, field in schema["properties"].items()}
    if "enum" in schema:
        return rnd.choice(schema["enum"])
    kind = schema.get("type")
    if kind == "array":
        return [_body(schema.get("items", {}), known, rnd)]
    if kind in {"integer", "number"}:
        return rnd.choice([1, 2, 10])
    return rnd.random() < 0.5 if kind == "boolean" else rnd.choice(VALID)


@pytest.mark.parametrize("who", ["visitor", "admin"])
def test_no_route_breaks_with_strange_input(seeded_client: TestClient, who: str) -> None:
    rnd = random.Random(20261228)
    client = TestClient(seeded_client.app, raise_server_exceptions=False, follow_redirects=False)
    if who == "admin":
        login_admin_with_2fa(client)
    api = client.app.openapi()  # type: ignore[attr-defined]
    broken: list[str] = []
    for path, operations in api["paths"].items():
        if path.endswith(LEAVES_THE_PANEL) or "lock-2fa" in path:
            continue
        for method, operation in operations.items():
            for _ in range(4):
                url = "/".join(
                    quote(rnd.choice([*TEXTS, "1"]) or "1", safe="") if part.startswith("{") else part
                    for part in path.split("/")
                )
                query = {p["name"]: rnd.choice(TEXTS) for p in operation.get("parameters", []) if p["in"] == "query"}
                sent = operation.get("requestBody", {}).get("content", {}).get("application/json")
                content = json.dumps(_body(sent["schema"], api["components"]["schemas"], rnd)) if sent else None
                response = client.request(
                    method, url, params=query, content=content, headers={"Content-Type": "application/json"}
                )
                # Sem chave de IA ou Google configurada, a recusa e esperada
                if response.status_code == 500 and "CONFIGURATION_ERROR" not in response.text:
                    broken.append(f"{method} {path} {query} {content and content[:200]}")
    assert broken == []
