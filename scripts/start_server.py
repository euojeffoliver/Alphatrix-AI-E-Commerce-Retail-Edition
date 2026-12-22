"""Sobe Wuzapi (porta 8080, compilando via Go ou usando Docker apos git clone) e ALPHATRIX FastAPI (porta 8000)."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import time

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts.run_wuzapi import (
    WUZAPI_DB_DIR,
    WUZAPI_DIR,
    WUZAPI_DOCKER_CONTAINER,
    _find_system_binary,
    ensure_wuzapi_binary,
    ensure_wuzapi_env,
    is_port_open,
    start_wuzapi_docker_fallback,
    wait_for_port,
)


def _stop_procs(procs: list[subprocess.Popen[bytes]], *, stop_docker: bool = False) -> None:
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

    if stop_docker:
        docker_bin = _find_system_binary("docker")
        if docker_bin:
            subprocess.run(
                [docker_bin, "stop", WUZAPI_DOCKER_CONTAINER],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )


def main() -> int:
    procs: list[subprocess.Popen[bytes]] = []
    started_docker_wuzapi = False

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

        # Sempre garante WUZAPI_* no .env antes de subir o FastAPI para evitar tokens vazios apos git clone
        cfg = ensure_wuzapi_env()
        api_env = os.environ.copy()
        for k, v in cfg.items():
            api_env.setdefault(k, v)

        if is_port_open("127.0.0.1", 8080):
            print(f"[Wuzapi] Instancia ja ativa detectada em {cfg['WUZAPI_BASE_URL']}.")
        else:
            bin_path = ensure_wuzapi_binary(auto_install=True)
            if bin_path is not None:
                WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
                wuz_env = api_env.copy()
                wuz_env["WUZAPI_ADMIN_TOKEN"] = cfg["WUZAPI_ADMIN_TOKEN"]
                wuzapi_cmd = [
                    str(bin_path),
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
                procs.append(subprocess.Popen(wuzapi_cmd, cwd=str(WUZAPI_DIR), env=wuz_env))
                wait_for_port("127.0.0.1", 8080, timeout=8.0)
            elif start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], port=8080):
                started_docker_wuzapi = True
                print(f"[Wuzapi] Container Docker iniciado em {cfg['WUZAPI_BASE_URL']}.")
            else:
                print(
                    "[Wuzapi] Aviso: nem Go nem Docker ativos para subir o Wuzapi automaticamente na porta 8080. "
                    "Instale o Go (`brew install go` / `apt install golang-go`) ou abra o Docker Desktop para ativar o WhatsApp."
                )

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
        api_proc = subprocess.Popen(uvicorn_cmd, cwd=str(BASE_DIR), env=api_env)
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
        _stop_procs(procs, stop_docker=started_docker_wuzapi)


if __name__ == "__main__":
    raise SystemExit(main())
