"""Sobe Wuzapi (porta 8080) e ALPHATRIX FastAPI (porta 8000) juntos em um unico terminal."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts.run_wuzapi import WUZAPI_BIN, WUZAPI_DB_DIR, WUZAPI_DIR, ensure_wuzapi_env


def _wait_port(host: str, port: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex((host, port)) == 0:
                return
        time.sleep(0.2)


def _stop_procs(procs: list[subprocess.Popen[bytes]]) -> None:
    for p in reversed(procs):
        if p.poll() is None:
            p.terminate()
    deadline = time.monotonic() + 4.0
    for p in reversed(procs):
        if p.poll() is None:
            remaining = max(0.2, deadline - time.monotonic())
            try:
                p.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                p.kill()


def main() -> int:
    procs: list[subprocess.Popen[bytes]] = []

    def _handle_signal(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        try:
            from scripts.recover_admin import ensure_persistent_secret_key
        except ImportError:
            from recover_admin import ensure_persistent_secret_key

        if ensure_persistent_secret_key():
            print("[ALPHATRIX] SECRET_KEY persistente salva no .env para manter 2FA e tokens válidos.")

        if WUZAPI_BIN.exists():
            WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
            cfg = ensure_wuzapi_env()
            env = os.environ.copy()
            env["WUZAPI_ADMIN_TOKEN"] = cfg["WUZAPI_ADMIN_TOKEN"]
            wuzapi_cmd = [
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
            print(f"[Wuzapi] Iniciando em {cfg['WUZAPI_BASE_URL']}...")
            procs.append(subprocess.Popen(wuzapi_cmd, cwd=str(WUZAPI_DIR), env=env))
            _wait_port("127.0.0.1", 8080)
        else:
            print("[Wuzapi] Binario nao encontrado; subindo apenas o servidor ALPHATRIX.")

        uvicorn_cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
        ]
        print("[ALPHATRIX] Iniciando em http://127.0.0.1:8000 (pressione Ctrl+C para parar tudo)...")
        api_proc = subprocess.Popen(uvicorn_cmd, cwd=str(BASE_DIR))
        procs.append(api_proc)

        while True:
            for p in procs:
                code = p.poll()
                if code is not None:
                    return code
            time.sleep(0.4)
    except KeyboardInterrupt:
        print("\nEncerrando servidores ALPHATRIX e Wuzapi...")
        return 0
    finally:
        _stop_procs(procs)


if __name__ == "__main__":
    raise SystemExit(main())
