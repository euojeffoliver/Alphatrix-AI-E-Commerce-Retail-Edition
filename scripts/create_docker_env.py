"""Cria o .env para rodar a loja com Docker neste computador, com todas as senhas ja preenchidas.

    python3 scripts/create_docker_env.py

Usa so a biblioteca padrao e nunca sobrescreve um .env existente. Para servidor, use create_prod_env.py.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import secrets

BASE_DIR = Path(__file__).resolve().parent.parent


def build_env(template: str) -> str:
    """Preenche o modelo. As senhas so usam letras e numeros."""
    values = {
        "SECRET_KEY": secrets.token_hex(32),
        "POSTGRES_PASSWORD": secrets.token_hex(24),
        "POSTGRES_APP_PASSWORD": secrets.token_hex(24),
        "WUZAPI_BASE_URL": "http://127.0.0.1:8080",
        "WUZAPI_ADMIN_TOKEN": secrets.token_hex(16),
        "WUZAPI_USER_TOKEN": secrets.token_hex(16),
        "WUZAPI_WEBHOOK_SECRET": secrets.token_hex(16),
        # O Wuzapi exige exatamente 32 caracteres
        "WUZAPI_GLOBAL_ENCRYPTION_KEY": secrets.token_hex(16),
    }
    text = template
    for name, value in values.items():
        text, count = re.subn(rf"(?m)^{name}=.*$", f'{name}="{value}"', text)
        if count != 1:
            raise SystemExit(f"{name} deveria aparecer uma vez no .env.example.")
    return text


def main() -> None:
    text = build_env((BASE_DIR / ".env.example").read_text(encoding="utf-8"))
    try:
        descriptor = os.open(BASE_DIR / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("O .env ja existe. Nada foi alterado.") from None
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    print("Criado o .env com senhas novas. Guarde esse arquivo: sem ele, os dados da loja nao abrem.")


if __name__ == "__main__":
    main()
