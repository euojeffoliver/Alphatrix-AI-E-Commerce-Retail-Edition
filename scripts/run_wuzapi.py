"""Inicializa o servidor local asternic/wuzapi e preenche credenciais WUZAPI_* no .env."""

from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

BASE_DIR = Path(__file__).resolve().parent.parent
WUZAPI_DIR = BASE_DIR / "data" / "wuzapi"
WUZAPI_BIN = WUZAPI_DIR / "wuzapi"
WUZAPI_DB_DIR = WUZAPI_DIR / "dbdata"
ENV_PATH = BASE_DIR / ".env"
ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"


def _read_env_lines(path: Path) -> list[str]:
    if path.exists():
        return path.read_text(encoding="utf-8").splitlines()
    if ENV_EXAMPLE_PATH.exists():
        return ENV_EXAMPLE_PATH.read_text(encoding="utf-8").splitlines()
    return []


def ensure_wuzapi_env() -> dict[str, str]:
    """Garante WUZAPI_BASE_URL/ADMIN_TOKEN/USER_TOKEN/WEBHOOK_SECRET no .env local sem apagar chaves existentes."""
    lines = _read_env_lines(ENV_PATH)
    parsed: dict[str, str] = {}
    for line in lines:
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=\s*(.*)\s*$", line)
        if m:
            raw = m.group(2).strip().strip('"').strip("'")
            parsed[m.group(1)] = raw

    defaults = {
        "WUZAPI_BASE_URL": "http://127.0.0.1:8080",
        "WUZAPI_ADMIN_TOKEN": f"wuz_adm_{secrets.token_hex(16)}",
        "WUZAPI_USER_TOKEN": f"aki_usr_{secrets.token_hex(16)}",
        "WUZAPI_WEBHOOK_SECRET": f"whk_sec_{secrets.token_hex(16)}",
    }

    updates: dict[str, str] = {}
    for key, fallback in defaults.items():
        current = parsed.get(key, "").strip()
        updates[key] = current if current else fallback

    out_lines: list[str] = []
    seen: set[str] = set()
    for line in lines:
        m = re.match(r"^\s*([A-Za-z0-9_]+)\s*=", line)
        if m and m.group(1) in updates:
            k = m.group(1)
            out_lines.append(f'{k}="{updates[k]}"')
            seen.add(k)
        else:
            out_lines.append(line)

    for k, v in updates.items():
        if k not in seen:
            out_lines.append(f'{k}="{v}"')

    ENV_PATH.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return updates


def main() -> int:
    if not WUZAPI_BIN.exists():
        print(f"Binário Wuzapi não encontrado em {WUZAPI_BIN}", file=sys.stderr)
        return 1

    WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
    cfg = ensure_wuzapi_env()
    env = os.environ.copy()
    env["WUZAPI_ADMIN_TOKEN"] = cfg["WUZAPI_ADMIN_TOKEN"]

    cmd = [
        str(WUZAPI_BIN),
        "-address",
        "127.0.0.1",
        "-port",
        "8080",
        "-datadir",
        str(WUZAPI_DB_DIR),
        "-admintoken",
        cfg["WUZAPI_ADMIN_TOKEN"],
    ]
    print(f"Iniciando Wuzapi em {cfg['WUZAPI_BASE_URL']} (datadir={WUZAPI_DB_DIR})...")
    proc = subprocess.Popen(cmd, cwd=str(WUZAPI_DIR), env=env)
    return proc.wait()


if __name__ == "__main__":
    if "--env-only" in sys.argv:
        ensure_wuzapi_env()
        print("WUZAPI_* gravado no .env com sucesso.")
    else:
        raise SystemExit(main())
