"""Cria deploy/.env.prod para um cliente novo, com senhas fortes e o dominio ja preenchidos.

Uso:
    python3 scripts/create_prod_env.py loja.cliente.com.br

Usa so a biblioteca padrao, para rodar em um servidor recem-criado. Nunca sobrescreve um arquivo existente.
"""

from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import re
import secrets

DEPLOY_DIR = Path(__file__).resolve().parent.parent / "deploy"


def build_env(template: str, domain: str) -> str:
    """Preenche o modelo. As senhas so usam caracteres seguros em URL."""
    store, redis = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    values = {
        "APP_DOMAIN": domain,
        "SECRET_KEY": secrets.token_urlsafe(48),
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "POSTGRES_APP_PASSWORD": store,
        "DATABASE_URL": f"postgresql+psycopg://alphatrix_app:{store}@postgres:5432/alphatrix",
        "REDIS_PASSWORD": redis,
        "REDIS_URL": f"redis://:{redis}@redis:6379/0",
        "ADMIN_SETUP_CODE": "-".join(secrets.token_hex(2).upper() for _ in range(4)),
        "OFFSITE_BACKUP_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
        "DATA_ENCRYPTION_KEYS_FILE": "/run/alphatrix-secrets/data_encryption_keys",
    }
    text = template.replace("loja.seudominio.com.br", domain)
    for name, value in values.items():
        text, count = re.subn(rf'(?m)^{name}=.*$', lambda _m: f'{name}="{value}"', text)
        if count != 1:
            raise SystemExit(f"{name} deveria aparecer uma vez no modelo.")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain", help="Dominio da loja, sem https://")
    domain = parser.parse_args().domain.strip().lower()
    if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", domain):
        raise SystemExit("Informe so o dominio, por exemplo: loja.cliente.com.br")
    text = build_env((DEPLOY_DIR / ".env.prod.example").read_text(encoding="utf-8"), domain)
    target = DEPLOY_DIR / ".env.prod"
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit("deploy/.env.prod ja existe. Nada foi alterado.") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(f"Criado {target}. Falta preencher Mercado Pago, e-mail do dono e SMTP.")
    print("O codigo para criar o primeiro administrador esta em ADMIN_SETUP_CODE, nesse arquivo.")
    print("Guarde OFFSITE_BACKUP_KEY fora do servidor. Sem ela, a copia externa do backup nao abre.")


if __name__ == "__main__":
    main()
