"""Inicializa (e instala automaticamente em Windows, Linux e macOS) o servidor local asternic/wuzapi."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any
import zipfile

import httpx

BASE_DIR = Path(__file__).resolve().parent.parent
WUZAPI_DIR = BASE_DIR / "data" / "wuzapi"
WUZAPI_BIN = WUZAPI_DIR / ("wuzapi.exe" if os.name == "nt" else "wuzapi")
WUZAPI_DB_DIR = WUZAPI_DIR / "dbdata"
ENV_PATH = BASE_DIR / ".env"
ENV_EXAMPLE_PATH = BASE_DIR / ".env.example"
# A mesma versao 1.1.2 dos docker-compose, presa pelo commit: codigo novo so entra depois de testado
WUZAPI_ARCHIVE_URL = "https://github.com/asternic/wuzapi/archive/edd722a4fb7e7e2a90a21052d99a41b7f5cca77c.zip"
WUZAPI_IMAGE = "asternic/wuzapi:1.1.2@sha256:d63441968c1588ba2e40d3ef16d544b267ed454a5de1e20754a2d12fd0202b7d"
GO_DL_JSON_URL = "https://go.dev/dl/?mode=json"
WUZAPI_DOCKER_CONTAINER = "alphatrix-wuzapi"

_EXTRA_BIN_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/local/bin",
    "/usr/local/go/bin",
    "/usr/local/bin",
)


def _find_system_binary(name: str) -> str | None:
    """Localiza binario no PATH atual ou nos diretorios padrao de macOS/Linux/Windows."""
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
    """Preenche as chaves do Wuzapi que faltarem no .env, sem mexer nas que existem."""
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
        "WUZAPI_USER_TOKEN": f"ax_usr_{secrets.token_hex(16)}",
        "WUZAPI_WEBHOOK_SECRET": f"whk_sec_{secrets.token_hex(16)}",
        # Sem ela fixa, o Wuzapi esquece a chave de assinatura ao reiniciar. Precisa ter 32 caracteres
        "WUZAPI_GLOBAL_ENCRYPTION_KEY": secrets.token_hex(16),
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


def _detect_go_platform() -> tuple[str, str, str]:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        go_os, ext = "darwin", "tar.gz"
    elif sys_name == "windows":
        go_os, ext = "windows", "zip"
    else:
        go_os, ext = "linux", "tar.gz"

    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        go_arch = "amd64"
    elif machine in {"arm64", "aarch64"}:
        go_arch = "arm64"
    elif machine in {"i386", "i686", "x86"}:
        go_arch = "386"
    else:
        go_arch = "amd64"
    return go_os, go_arch, ext


def _download_file(client: httpx.Client, url: str, dest: Path) -> None:
    with client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as fp:
            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                if chunk:
                    fp.write(chunk)


def _install_portable_go(tmp_dir: Path) -> str | None:
    """Baixa o Go do go.dev, confere o SHA-256 e usa em uma pasta temporaria."""
    go_os, go_arch, ext = _detect_go_platform()
    print(f"[Wuzapi] Baixando o Go para {go_os}/{go_arch} (uns 75 MB). Ele so monta o Wuzapi e e apagado no fim.")

    try:
        with httpx.Client(timeout=180.0, follow_redirects=True) as client:
            releases = client.get(GO_DL_JSON_URL).json()
            chosen_file: dict[str, Any] | None = None
            for rel in releases:
                if not rel.get("stable"):
                    continue
                for f in rel.get("files", []):
                    if (
                        f.get("os") == go_os
                        and f.get("arch") == go_arch
                        and f.get("kind") == "archive"
                        and str(f.get("filename", "")).endswith(f".{ext}")
                    ):
                        chosen_file = f
                        break
                if chosen_file is not None:
                    break

            if chosen_file is None:
                return None

            filename = str(chosen_file["filename"])
            expected_sha256 = str(chosen_file.get("sha256") or "").lower()
            archive_path = tmp_dir / filename
            _download_file(client, f"https://go.dev/dl/{filename}", archive_path)

            h = hashlib.sha256()
            with open(archive_path, "rb") as fp:
                for chunk in iter(lambda: fp.read(1024 * 256), b""):
                    h.update(chunk)
            if h.hexdigest().lower() != expected_sha256:
                raise RuntimeError(f"Checksum SHA-256 divergente ao baixar {filename}.")

            toolchain_dir = tmp_dir / "toolchain"
            toolchain_dir.mkdir(parents=True, exist_ok=True)
            if ext == "zip":
                with zipfile.ZipFile(archive_path, "r") as zf:
                    zf.extractall(toolchain_dir)
            else:
                with tarfile.open(archive_path, "r:gz") as tf:
                    tf.extractall(toolchain_dir, filter="data")

            go_exe = "go.exe" if os.name == "nt" else "go"
            go_bin = toolchain_dir / "go" / "bin" / go_exe
            return str(go_bin) if go_bin.is_file() else None
    except Exception as exc:
        print(f"[Wuzapi] Falha ao baixar Go portatil: {exc}", file=sys.stderr)
        return None


def _download_wuzapi_source(tmp_dir: Path) -> Path | None:
    """Baixa codigo-fonte do asternic/wuzapi via HTTPS ZIP (sem depender do git CLI)."""
    src_zip = tmp_dir / "wuzapi-main.zip"
    extract_dir = tmp_dir / "src"
    try:
        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            _download_file(client, WUZAPI_ARCHIVE_URL, src_zip)
        with zipfile.ZipFile(src_zip, "r") as zf:
            zf.extractall(extract_dir)
        for child in extract_dir.iterdir():
            if child.is_dir() and (child / "go.mod").is_file():
                return child
        return None
    except Exception as exc:
        print(f"[Wuzapi] Falha ao baixar codigo-fonte do Wuzapi: {exc}", file=sys.stderr)
        return None


def ensure_wuzapi_binary(*, auto_install: bool = True) -> Path | None:
    """Devolve o programa do Wuzapi, compilando na primeira vez."""
    if WUZAPI_BIN.is_file():
        try:
            os.chmod(WUZAPI_BIN, 0o755)
        except OSError:
            pass
        return WUZAPI_BIN

    if not auto_install:
        return None

    print("[Wuzapi] Primeira vez neste computador: montando o servico do WhatsApp. Leva alguns minutos e so acontece uma vez.")
    WUZAPI_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="wuzapi_build_", ignore_cleanup_errors=True) as tmp_str:
            tmp_dir = Path(tmp_str)
            go_bin = _find_system_binary("go.exe" if os.name == "nt" else "go") or _install_portable_go(tmp_dir)
            if not go_bin:
                return None

            src_dir = _download_wuzapi_source(tmp_dir)
            if src_dir is None:
                return None

            build_env = os.environ.copy()
            go_dir = str(Path(go_bin).parent)
            build_env["PATH"] = f"{go_dir}{os.pathsep}{build_env.get('PATH', '')}"
            # asternic/wuzapi usa modernc.org/sqlite (Go puro): CGO_ENABLED=0 dispensa gcc/MinGW/Xcode
            build_env["CGO_ENABLED"] = "0"
            build_env["GOPATH"] = str(tmp_dir / "gopath")
            build_env["GOMODCACHE"] = str(tmp_dir / "gomodcache")
            build_env["GOCACHE"] = str(tmp_dir / "gocache")

            subprocess.run(
                [go_bin, "build", "-modcacherw", "-o", str(WUZAPI_BIN), "."],
                cwd=str(src_dir),
                env=build_env,
                check=True,
                timeout=1200,
            )
            static_src = src_dir / "static"
            static_dst = WUZAPI_DIR / "static"
            if static_src.is_dir() and not static_dst.exists():
                shutil.copytree(static_src, static_dst)

        try:
            os.chmod(WUZAPI_BIN, 0o755)
        except OSError:
            pass
        print(f"[Wuzapi] Binario compilado com sucesso em {WUZAPI_BIN}")
        return WUZAPI_BIN
    except Exception as exc:
        print(f"[Wuzapi] Falha ao compilar asternic/wuzapi: {exc}", file=sys.stderr)
        return None


def start_wuzapi_docker_fallback(admin_token: str, encryption_key: str, *, port: int = 8080) -> bool:
    """Sobe o Wuzapi pelo Docker quando nao deu para compilar."""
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
                "-e",
                f"WUZAPI_GLOBAL_ENCRYPTION_KEY={encryption_key}",
                "-v",
                f"{WUZAPI_DB_DIR.resolve()}:/app/dbdata",
                WUZAPI_IMAGE,
            ],
            check=True,
            timeout=120,
        )
        return wait_for_port("127.0.0.1", port, timeout=12.0)
    except Exception as exc:
        print(f"[Wuzapi] Falha ao iniciar fallback Docker do Wuzapi: {exc}", file=sys.stderr)
        return False


def ensure_local_wuzapi_running(*, port: int = 8080, wait_seconds: float = 8.0) -> dict[str, Any]:
    """Liga o Wuzapi na porta 8080, direto ou pelo Docker, se ele ainda nao estiver ligado."""
    cfg = ensure_wuzapi_env()
    if is_port_open("127.0.0.1", port):
        return {"running": True, "mode": "already_running", "config": cfg}

    bin_path = ensure_wuzapi_binary(auto_install=True)
    if bin_path is not None:
        WUZAPI_DB_DIR.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(cfg)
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
            # A loja baixa so a foto e o audio que a IA for ler
            "-skipmedia",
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

    if start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], cfg["WUZAPI_GLOBAL_ENCRYPTION_KEY"], port=port):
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
        env.update(cfg)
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
            # A loja baixa so a foto e o audio que a IA for ler
            "-skipmedia",
        ]
        print(f"Iniciando Wuzapi em {cfg['WUZAPI_BASE_URL']} (datadir={WUZAPI_DB_DIR})...")
        proc = subprocess.Popen(cmd, cwd=str(WUZAPI_DIR), env=env)
        return proc.wait()

    if start_wuzapi_docker_fallback(cfg["WUZAPI_ADMIN_TOKEN"], cfg["WUZAPI_GLOBAL_ENCRYPTION_KEY"], port=8080):
        print(f"[Wuzapi] Container Docker ativo em {cfg['WUZAPI_BASE_URL']}.")
        return 0

    print(
        "Nao foi possivel iniciar o Wuzapi automaticamente. Verifique a conexao com a internet na 1a execucao "
        "ou abra o Docker Desktop.",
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
