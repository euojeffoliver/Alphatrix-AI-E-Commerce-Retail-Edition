"""Liga a loja no computador: Wuzapi na porta 8080 e ALPHATRIX na 8000.

Com --rede, a loja tambem abre no celular e em outros computadores do mesmo Wi-Fi.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from scripts import local_postgres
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


def _network_address() -> str | None:
    """Endereco deste computador no Wi-Fi. O connect em UDP so escolhe a placa de rede: nada e enviado."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
        except OSError:
            return None
        return str(probe.getsockname()[0])


def main(argv: list[str] | None = None) -> int:
    """Liga tudo com um comando: banco, WhatsApp e loja. Ctrl+C desliga o que foi ligado aqui."""
    parser = argparse.ArgumentParser(description="Liga a loja neste computador.")
    parser.add_argument("--rede", action="store_true", help="abre a loja para os aparelhos do mesmo Wi-Fi")
    on_network = parser.parse_args(argv).rede
    if is_port_open("127.0.0.1", 8000):
        print("[ALPHATRIX] A loja já está ligada. Desligue a outra janela com Ctrl+C e tente de novo.")
        return 1
    procs: list[subprocess.Popen[bytes]] = []
    started_docker_wuzapi = started_postgres = False

    def _handle_signal(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        try:
            from scripts.recover_admin import LOST_KEY, ensure_persistent_secret_key, would_lock_the_store
        except ImportError:
            from recover_admin import LOST_KEY, ensure_persistent_secret_key, would_lock_the_store

        if would_lock_the_store():
            print(LOST_KEY)
            return 1

        if ensure_persistent_secret_key():
            print("[ALPHATRIX] SECRET_KEY persistente salva no .env para manter 2FA e tokens válidos.")

        # Projeto recem clonado: preenche as chaves do Wuzapi antes de ligar a loja
        cfg = ensure_wuzapi_env()
        api_env = os.environ.copy()
        for k, v in cfg.items():
            api_env.setdefault(k, v)

        # Le o .env como a loja le. Com o PostgreSQL deste computador, liga o banco antes dela
        from app.config import get_settings

        started_postgres = local_postgres.start_for(get_settings().database_url)
        if started_postgres:
            print("[PostgreSQL] Banco da loja ligado.")
            # O backup diario usa o pg_dump da mesma versao do banco
            api_env["PATH"] = f"{local_postgres.BIN}{os.pathsep}{api_env.get('PATH', '')}"

        if is_port_open("127.0.0.1", 8080):
            print(f"[Wuzapi] Instancia ja ativa detectada em {cfg['WUZAPI_BASE_URL']}.")
        else:
            bin_path = ensure_wuzapi_binary(auto_install=True)
            if bin_path is not None:
                WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
                wuz_env = api_env.copy()
                wuz_env.update(cfg)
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
                    # A loja baixa so a foto e o audio que a IA for ler
                    "-skipmedia",
                ]
                print(f"[Wuzapi] Iniciando em {cfg['WUZAPI_BASE_URL']}...")
                procs.append(subprocess.Popen(wuzapi_cmd, cwd=str(WUZAPI_DIR), env=wuz_env))
                wait_for_port("127.0.0.1", 8080, timeout=8.0)
            elif start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], cfg["WUZAPI_GLOBAL_ENCRYPTION_KEY"], port=8080):
                started_docker_wuzapi = True
                print(f"[Wuzapi] Container Docker iniciado em {cfg['WUZAPI_BASE_URL']}.")
            else:
                print(
                    "[Wuzapi] Aviso: nao foi possivel baixar/iniciar o Wuzapi automaticamente na porta 8080. "
                    "Verifique a conexao com a internet na 1a execucao ou abra o Docker Desktop para ativar o WhatsApp."
                )

        if on_network:
            # Um erro mostraria o codigo da loja para quem estiver na rede
            api_env["DEBUG"] = "false"
        uvicorn_cmd = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0" if on_network else "127.0.0.1",  # nosec B104
            "--port",
            "8000",
        ]
        print("[ALPHATRIX] Iniciando em http://127.0.0.1:8000 (pressione Ctrl+C para parar tudo)...")
        if on_network:
            address = _network_address()
            print(
                f"[ALPHATRIX] Nos outros aparelhos do mesmo Wi-Fi: http://{address}:8000"
                if address
                else "[ALPHATRIX] Este computador está sem rede: a loja só abre nele."
            )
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
        if started_postgres:
            local_postgres.stop()


if __name__ == "__main__":
    raise SystemExit(main())
