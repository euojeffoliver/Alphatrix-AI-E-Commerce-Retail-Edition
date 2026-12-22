"""Inicializa (e instala automaticamente via Go ou Docker em clones limpos) o servidor local asternic/wuzapi."""

from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
WUZAPI_DIR = BASE_DIR / "data" / "wuzapi"
WUZAPI_BIN = WUZAPI_DIR / "wuzapi"
WUZAPI_DB_DIR = WUZAPI_DIR / "dbdata"
ENV_PATH = BASE_DIR / ".env"
ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"
WUZAPI_REPO_URL = "https://github.com/asternic/wuzapi.git"
WUZAPI_DOCKER_CONTAINER = "alphatrix-wuzapi"

_EXTRA_BIN_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/local/bin",
    "/usr/local/go/bin",
    "/usr/local/bin",
)


def _find_system_binary(name: str) -> str | None:
    """Localiza binario no PATH atual ou nos diretorios padrao de macOS/Linux."""
    found = shutil.which(name)
    if found:
        return found
    for folder in _EXTRA_BIN_DIRS:
        candidate = Path(folder) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def is_port_open(host: str = "127.0.0.1", port: int = 8080, timeout: float = 0.6) -> bool:
    """Verifica se ja existe uma instancia Wuzapi escutando na porta alvo."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex((host, port)) == 0
    except OSError:
        return False


def wait_for_port(host: str = "127.0.0.1", port: int = 8080, timeout: float = 8.0) -> bool:
    """Aguarda ate que a porta TCP passe a aceitar conexoes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_open(host, port):
            return True
        time.sleep(0.25)
    return is_port_open(host, port)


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


def ensure_wuzapi_binary(*, auto_install: bool = True) -> Path | None:
    """Retorna o binario local data/wuzapi/wuzapi, compilando-o via Go automaticamente apos git clone."""
    bin_name = "wuzapi.exe" if os.name == "nt" else "wuzapi"
    target_bin = WUZAPI_DIR / bin_name
    if target_bin.is_file():
        try:
            os.chmod(target_bin, 0o755)
        except OSError:
            pass
        return target_bin
    if WUZAPI_BIN.is_file():
        try:
            os.chmod(WUZAPI_BIN, 0o755)
        except OSError:
            pass
        return WUZAPI_BIN

    if not auto_install:
        return None

    git_bin = _find_system_binary("git")
    go_bin = _find_system_binary("go")
    if not git_bin or not go_bin:
        return None

    print("[Wuzapi] Clone limpo detectado: baixando e compilando asternic/wuzapi localmente com Go (1a vez)...")
    WUZAPI_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="wuzapi_build_") as tmp_dir:
            src_dir = Path(tmp_dir) / "wuzapi"
            subprocess.run(
                [git_bin, "clone", "--depth", "1", WUZAPI_REPO_URL, str(src_dir)],
                check=True,
                timeout=120,
            )
            build_env = os.environ.copy()
            go_dir = str(Path(go_bin).parent)
            build_env["PATH"] = f"{go_dir}{os.pathsep}{build_env.get('PATH', '')}"
            subprocess.run(
                [go_bin, "build", "-o", str(target_bin), "."],
                cwd=str(src_dir),
                env=build_env,
                check=True,
                timeout=240,
            )
            static_src = src_dir / "static"
            static_dst = WUZAPI_DIR / "static"
            if static_src.is_dir() and not static_dst.exists():
                shutil.copytree(static_src, static_dst)

        try:
            os.chmod(target_bin, 0o755)
        except OSError:
            pass
        print(f"[Wuzapi] Binario compilado com sucesso em {target_bin}")
        return target_bin
    except Exception as exc:
        print(f"[Wuzapi] Falha ao compilar asternic/wuzapi via Go: {exc}", file=sys.stderr)
        return None


def start_wuzapi_docker_fallback(admin_token: str, *, port: int = 8080) -> bool:
    """Sobe asternic/wuzapi via Docker caso Go nao esteja instalado na maquina."""
    docker_bin = _find_system_binary("docker")
    if not docker_bin:
        return False

    try:
        info = subprocess.run(
            [docker_bin, "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=6,
        )
        if info.returncode != 0:
            return False

        WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [docker_bin, "rm", "-f", WUZAPI_DOCKER_CONTAINER],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        print("[Wuzapi] Subindo container Docker asternic/wuzapi na porta 8080...")
        subprocess.run(
            [
                docker_bin,
                "run",
                "-d",
                "--name",
                WUZAPI_DOCKER_CONTAINER,
                "-p",
                f"127.0.0.1:{port}:8080",
                "-e",
                f"WUZAPI_ADMIN_TOKEN={admin_token}",
                "-v",
                f"{WUZAPI_DB_DIR.resolve()}:/app/dbdata",
                "asternic/wuzapi:latest",
            ],
            check=True,
            timeout=120,
        )
        return wait_for_port("127.0.0.1", port, timeout=12.0)
    except Exception as exc:
        print(f"[Wuzapi] Falha ao iniciar fallback Docker do Wuzapi: {exc}", file=sys.stderr)
        return False


def ensure_local_wuzapi_running(*, port: int = 8080, wait_seconds: float = 8.0) -> dict[str, Any]:
    """Garante que o servidor local Wuzapi esteja rodando em 127.0.0.1:8080 (binario Go ou Docker)."""
    cfg = ensure_wuzapi_env()
    if is_port_open("127.0.0.1", port):
        return {"running": True, "mode": "already_running", "config": cfg}

    bin_path = ensure_wuzapi_binary(auto_install=True)
    if bin_path is not None:
        WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WUZAPI_ADMIN_TOKEN"] = cfg["WUZAPI_ADMIN_TOKEN"]
        cmd = [
            str(bin_path),
            "-address",
            "127.0.0.1",
            "-port",
            str(port),
            "-datadir",
            str(WUZAPI_DB_DIR),
            "-admintoken",
            cfg["WUZAPI_ADMIN_TOKEN"],
        ]
        log_path = WUZAPI_DIR / "wuzapi_runtime.log"
        with open(log_path, "ab") as log_file:
            subprocess.Popen(
                cmd,
                cwd=str(WUZAPI_DIR),
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
            )
        if wait_for_port("127.0.0.1", port, timeout=wait_seconds):
            return {"running": True, "mode": "native_binary", "config": cfg}

    if start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], port=port):
        return {"running": True, "mode": "docker", "config": cfg}

    return {"running": False, "mode": "missing_runtime", "config": cfg}


def main() -> int:
    cfg = ensure_wuzapi_env()
    if is_port_open("127.0.0.1", 8080):
        print(f"[Wuzapi] Ja existe uma instancia ativa em {cfg['WUZAPI_BASE_URL']}.")
        return 0

    bin_path = ensure_wuzapi_binary(auto_install=True)
    if bin_path is not None:
        WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WUZAPI_ADMIN_TOKEN"] = cfg["WUZAPI_ADMIN_TOKEN"]
        cmd = [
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
        print(f"Iniciando Wuzapi em {cfg['WUZAPI_BASE_URL']} (datadir={WUZAPI_DB_DIR})...")
        proc = subprocess.Popen(cmd, cwd=str(WUZAPI_DIR), env=env)
        return proc.wait()

    if start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], port=8080):
        print(f"[Wuzapi] Container Docker ativo em {cfg['WUZAPI_BASE_URL']}.")
        return 0

    print(
        "Nao foi possivel iniciar o Wuzapi automaticamente: instale o Go (`brew install go` / `apt install golang-go`) "
        "ou inicie o Docker Desktop para compilacao/execucao automatica.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    if "--env-only" in sys.argv:
        ensure_wuzapi_env()
        print("WUZAPI_* gravado no .env com sucesso.")
    elif "--install-only" in sys.argv:
        ensure_wuzapi_env()
        installed = ensure_wuzapi_binary(auto_install=True)
        raise SystemExit(0 if installed else 1)
    else:
        raise SystemExit(main())
