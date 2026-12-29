"""O que protege o repositorio: segredo fora do Git, CI com codigo travado e nada de acesso sobrando."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
COMPOSES = [ROOT / "docker-compose.yml", ROOT / "deploy" / "docker-compose.prod.yml"]
needs_git = pytest.mark.skipif(not (ROOT / ".git").exists() or not shutil.which("git"), reason="precisa do Git")


def ignored(name: str) -> bool:
    command = ["git", "check-ignore", "-q", "--no-index", name]
    return subprocess.run(command, cwd=ROOT, check=False).returncode == 0


@needs_git
@pytest.mark.parametrize(
    "name",
    [
        ".env", ".env.local", "deploy/.env.prod", "loja.env", "deploy/secrets/data_encryption_keys",
        "app/chave.pem", "client_secret_1.json", "google-credentials.json", "id_ed25519", ".aws/credentials",
        "data/alphatrix.db", "data/wuzapi/users.db", "data/pasta-nova/conversa.txt", "banco.dump", "clientes.csv",
        "app/catalogo.pdf", "erro.log", "sessao.har", "AUDITORIA.md", ".vscode/settings.json",
    ],
)
def test_private_files_never_reach_git(name: str) -> None:
    assert ignored(name)


@needs_git
@pytest.mark.parametrize(
    "name",
    [
        ".env.example", "deploy/.env.prod.example", "data/uploads/.gitkeep", "requirements.txt",
        "app/lib/novo.py", "app/build/novo.py", "app/evals/cases.json", "docs/SECURITY.md", ".github/dependabot.yml",
    ],
)
def test_the_ignore_list_does_not_hide_what_the_store_needs(name: str) -> None:
    assert not ignored(name)


def test_the_docker_image_only_receives_what_is_allowed() -> None:
    lines = [line for line in (ROOT / ".dockerignore").read_text().splitlines() if line and line[0] != "#"]
    allowed = {line[1:] for line in lines if line.startswith("!")}
    copied = set(re.findall(r"^COPY (\S+)", (ROOT / "Dockerfile").read_text(), re.MULTILINE))
    assert lines[0] == "*" and allowed == copied


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_workflows_run_only_pinned_code_with_the_least_access(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    flow = yaml.safe_load(text)
    assert flow["permissions"] == {}, "acesso so por trabalho"
    # O YAML le a palavra `on` como verdadeiro
    assert not {"pull_request_target", "workflow_run", "issue_comment"} & set(flow[True])
    for used in re.findall(r"uses: (\S+)", text):
        assert used.startswith("$/") or re.search(r"@[0-9a-f]{40}$", used), f"{used} pode mudar sem aviso"
    for job in flow["jobs"].values():
        assert job["permissions"]["contents"] == "read"
        for service in job.get("services", {}).values():
            assert "@sha256:" in service["image"]
        for step in job.get("steps", []):
            assert "${{" not in step.get("run", ""), "texto de fora viraria comando"
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_ai_keys_and_publishing_wait_for_the_owner() -> None:
    flows = {path.name: yaml.safe_load(path.read_text(encoding="utf-8")) for path in WORKFLOWS}
    assert flows["evals.yml"]["jobs"]["evals"]["environment"] == "evals-ia"
    publish = flows["release.yml"]["jobs"]["publish"]
    assert publish["environment"] == "publicacao" and publish["needs"] == ["tests"]
    # Fora dali, nenhum fluxo escreve nem recebe chave
    for name, flow in flows.items():
        for job_name, job in flow["jobs"].items():
            writes = {key for key, access in job["permissions"].items() if access == "write"}
            if job_name != "publish":
                assert writes <= {"security-events"}, f"{name}: {job_name}"
    assert [path.name for path in WORKFLOWS if "secrets." in path.read_text(encoding="utf-8")] == ["evals.yml"]


def test_images_are_locked_by_fingerprint() -> None:
    images = re.findall(r"^FROM (\S+)", (ROOT / "Dockerfile").read_text(), re.MULTILINE)
    for path in COMPOSES:
        images += [s["image"] for s in yaml.safe_load(path.read_text())["services"].values() if "image" in s]
    for script in (ROOT / "scripts").glob("*.sh"):
        images += re.findall(r"^\s+(alpine:\S+)", script.read_text(), re.MULTILINE)
    assert images and not [image for image in images if "@sha256:" not in image]


@pytest.mark.parametrize("name", ["requirements", "requirements-ci"])
def test_every_package_is_locked_with_a_hash(name: str) -> None:
    wanted = re.findall(r"^([A-Za-z0-9_.-]+)(?:\[.*\])?==(\S+)", (ROOT / f"{name}.in").read_text(), re.MULTILINE)
    blocks = re.split(r"\n(?=[a-z0-9])", (ROOT / f"{name}.txt").read_text())
    locked = {}
    for block in blocks:
        if match := re.match(r"([a-z0-9-]+)(?:\[.*\])?==([^\s;]+)", block):
            assert "--hash=sha256:" in block, match[1]
            locked[match[1]] = match[2]
    assert wanted
    for package, version in wanted:
        assert locked.get(re.sub(r"[-_.]+", "-", package).lower()) == version, f"gere {name}.txt de novo: {package}"


@needs_git
def test_a_key_is_stopped_before_the_commit_and_never_shown(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    def check(*args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(ROOT / "scripts" / "check_before_push.py"), *args]
        return subprocess.run(command, cwd=tmp_path, check=False, capture_output=True, text=True)

    git("init", "-q")
    (tmp_path / ".gitignore").write_text(".env\n")
    (tmp_path / "loja.py").write_text("limpo = True\n")
    git("add", ".")
    assert check("--staged").returncode == 0

    key = "gsk_" + "a1B2c3D4e5" * 4
    (tmp_path / "loja.py").write_text(f"\nCHAVE = '{key}'\n")
    git("add", ".")
    result = check("--staged")
    assert result.returncode == 1 and "loja.py:2: chave de IA" in result.stdout and key not in result.stdout

    # Apagar o arquivo nao apaga o historico
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "chave", "--no-verify")
    (tmp_path / "loja.py").write_text("limpo = True\n")
    assert "versao antiga" in check().stdout

    # Senha sem formato conhecido, comparada com o .env deste computador
    (tmp_path / ".env").write_text("SMTP_PASSWORD='cavalo-bateria-grampo'\n")
    (tmp_path / "loja.py").write_text("senha = 'cavalo-bateria-grampo'\n")
    git("add", ".")
    result = check("--staged")
    assert "valor de SMTP_PASSWORD" in result.stdout and "cavalo" not in result.stdout

    (tmp_path / "loja.py").write_text("limpo = True\n")
    git("add", ".")
    git("add", "-f", ".env")
    assert ".env: arquivo proibido" in check("--staged").stdout
