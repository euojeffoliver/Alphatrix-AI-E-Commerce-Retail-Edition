"""Confere um projeto recem-clonado: liga tudo pelo start_server.py, conversa com a loja, desliga e liga de novo.

A segunda vez importa: com a chave trocada no meio do caminho, a loja nao abriria o proprio banco.

    python scripts/check_clean_start.py
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts.run_wuzapi import is_port_open  # noqa: E402

STORE = "http://127.0.0.1:8000"
LIMIT_SECONDS = 180


def _ports_in_use() -> bool:
    return is_port_open(port=8000) or is_port_open(port=8080)


def _wait_until(ready: Callable[[], bool], seconds: int) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if ready():
            return True
        time.sleep(1)
    return False


def _store_answers() -> bool:
    try:
        return is_port_open(port=8080) and httpx.get(f"{STORE}/health", timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def _turn_off(server: subprocess.Popen[bytes]) -> None:
    if os.name == "nt":  # No Windows, encerrar so o programa principal deixaria a loja e o Wuzapi ligados
        subprocess.run(["taskkill", "/PID", str(server.pid), "/T", "/F"], check=False, capture_output=True)
    else:
        server.terminate()
    server.wait(timeout=20)


def _run_once() -> bool:
    server = subprocess.Popen([sys.executable, "scripts/start_server.py"], cwd=BASE_DIR)
    try:
        if not _wait_until(lambda: server.poll() is not None or _store_answers(), LIMIT_SECONDS):
            return False
        if server.poll() is not None:
            return False
        # A conversa fica cifrada no banco: e ela que a proxima vez precisa conseguir ler.
        # Sem chave de IA a resposta e o aviso para conectar uma, e a conversa e guardada do mesmo jeito
        answer = httpx.post(f"{STORE}/api/v1/chat/message", json={"message": "Oi"}, timeout=60)
        return answer.status_code == 200 or answer.json()["error"]["code"] == "CONFIGURATION_ERROR"
    finally:
        _turn_off(server)


def main() -> int:
    """Devolve 0 quando a loja e o WhatsApp respondem nas duas vezes."""
    if _ports_in_use():
        print("Desligue a loja e o Wuzapi antes: a conferencia precisa das portas 8000 e 8080 livres.")
        return 1
    for turn in ("primeira", "segunda"):
        if not _run_once():
            print(f"A {turn} vez falhou. O motivo esta nas linhas acima.")
            return 1
        print(f"Loja e WhatsApp ligados na {turn} vez.")
        _wait_until(lambda: not _ports_in_use(), 30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
