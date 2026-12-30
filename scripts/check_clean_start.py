"""Confere um projeto recem-clonado: liga tudo pelo start_server.py e espera a loja e o WhatsApp responderem.

    python scripts/check_clean_start.py
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import time

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts.run_wuzapi import is_port_open  # noqa: E402

LIMIT_SECONDS = 180


def _store_answers() -> bool:
    try:
        return httpx.get("http://127.0.0.1:8000/health", timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def main() -> int:
    """Devolve 0 quando os dois respondem."""
    if is_port_open(port=8000) or is_port_open(port=8080):
        print("Desligue a loja e o Wuzapi antes: a conferencia precisa das portas 8000 e 8080 livres.")
        return 1
    server = subprocess.Popen([sys.executable, "scripts/start_server.py"], cwd=BASE_DIR)
    try:
        deadline = time.monotonic() + LIMIT_SECONDS
        while time.monotonic() < deadline and server.poll() is None:
            if is_port_open(port=8080) and _store_answers():
                print("Loja e WhatsApp ligados.")
                return 0
            time.sleep(1)
        print("A loja ou o WhatsApp nao respondeu. O motivo esta nas linhas acima.")
        return 1
    finally:
        server.terminate()
        server.wait(timeout=20)


if __name__ == "__main__":
    raise SystemExit(main())
