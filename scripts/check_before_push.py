"""Procura senhas, chaves e arquivos proibidos antes de o codigo sair deste computador.

    python3 scripts/check_before_push.py            # tudo o que iria para o Git, mais o historico
    python3 scripts/check_before_push.py --staged   # so o que esta no proximo commit

Roda nos ganchos de .githooks e no CI. So usa a biblioteca padrao e nunca mostra o valor encontrado.
Nomes que nao podem aparecer ficam em .git/info/termos-proibidos, um por linha. Esse arquivo nunca sai daqui.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import re
import subprocess
import sys

SECRETS = {
    "chave privada": r"-----BEGIN [A-Z ]*PRIVATE KEY-----\s+[A-Za-z0-9+/=]{40}",
    "chave do Google": r"\bAIza[\w-]{35}",
    "acesso do Google": r"\bGOCSPX-[\w-]{20,}|\bya29\.[\w-]{20,}",
    "chave de IA": r"\bsk-[\w-]{20,}|\bgsk_\w{20,}|\btvly-[\w-]{16,}",
    "token do Mercado Pago": r"\b(?:APP_USR|TEST)-(?:\d{10,}-\d{6}-[0-9a-f]{30,}|[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})",
    "token da Meta": r"\bEAA[A-Za-z0-9]{30,}",
    "token do GitHub": r"\bgh[pousr]_\w{30,}|\bgithub_pat_\w{30,}",
    "chave da AWS": r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    "token do Slack": r"\bxox[abeprs]-[\w-]{10,}",
    "chave da Stripe": r"\b[rs]k_live_\w{16,}",
    "sessao assinada": r"\beyJ[\w-]{15,}\.eyJ[\w-]{15,}\.[\w-]{10,}",
}
PATTERNS = {name: re.compile(pattern.encode()) for name, pattern in SECRETS.items()}
# O proprio valor precisa dizer que e de mentira; um comentario ao lado nao basta
FAKE = re.compile(rb"fals[ao]|fake|teste|exemplo|example|dummy", re.IGNORECASE)
PRIVATE_SETTING = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|SETUP_CODE")


def git(*args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(["git", *args], input=stdin, capture_output=True, check=True).stdout


def names(*args: str) -> list[str]:
    return [name for name in git(*args, "-z").decode().split("\0") if name]


def staged() -> Iterator[tuple[str, bytes]]:
    for name in names("diff", "--cached", "--name-only", "--diff-filter=ACMRT"):
        yield name, git("show", f":{name}")


def current() -> Iterator[tuple[str, bytes]]:
    for name in names("ls-files", "--cached", "--others", "--exclude-standard"):
        if (path := Path(name)).is_file():
            yield name, path.read_bytes()


def history() -> Iterator[tuple[str, bytes]]:
    named = dict(
        line.split(" ", 1) for line in git("rev-list", "--objects", "--all").decode().splitlines() if " " in line
    )
    data, position = git("cat-file", "--batch", stdin="\n".join(named).encode()), 0
    while position < len(data):
        end = data.index(b"\n", position)
        sha, kind, size = data[position:end].decode().split()
        start, position = end + 1, end + 2 + int(size)
        if kind == "blob":
            yield f"{named[sha]} (versao antiga {sha[:8]})", data[start : start + int(size)]


def private_values() -> dict[str, bytes]:
    """Senhas do .env e nomes proibidos deste computador. No CI nao existe nenhum dos dois."""
    found: dict[str, bytes] = {}
    for file in (Path(".env"), Path("deploy/.env.prod")):
        for line in file.read_text(encoding="utf-8").splitlines() if file.is_file() else ():
            key, _, value = line.partition("=")
            value = value.strip().strip("\"'")
            if match := re.search(r"://[^:/@]*:([^@]+)@", value):
                value = match[1]
            elif not PRIVATE_SETTING.search(key) or "/" in value:
                continue
            if len(value) >= 10:
                found[f"valor de {key.strip()} do {file}"] = value.encode()
    terms = Path(git("rev-parse", "--git-path", "info/termos-proibidos").decode().strip())
    for number, term in enumerate(terms.read_text(encoding="utf-8").split("\n") if terms.is_file() else (), 1):
        if term.strip():
            found[f"nome proibido {number}"] = term.strip().lower().encode()
    return found


def problems(files: Iterator[tuple[str, bytes]], private: dict[str, bytes]) -> Iterator[str]:
    for name, data in files:
        for kind, pattern in PATTERNS.items():
            for match in pattern.finditer(data):
                if not FAKE.search(match[0]):
                    line = data.count(b"\n", 0, match.start()) + 1
                    yield f"{name}:{line}: {kind}"
        lowered = data.lower() + name.lower().encode()
        yield from (
            f"{name}: {kind}"
            for kind, value in private.items()
            if value in (lowered if kind.startswith("nome") else data)
        )


def main() -> int:
    only_staged = "--staged" in sys.argv[1:]
    # Arquivo que o .gitignore barra e entrou mesmo assim, com `git add -f`
    found = [f"{name}: arquivo proibido pelo .gitignore" for name in names("ls-files", "-ci", "--exclude-standard")]
    private = private_values()
    for files in (staged(),) if only_staged else (current(), history()):
        found += problems(files, private)
    if found:
        print("Nada deve sair deste computador ainda. Encontrei:", *sorted(set(found)), sep="\n  ")
        print("Se for uma chave de verdade, troque a chave no provedor: apagar o arquivo nao basta.")
        return 1
    print("Nenhuma senha, chave ou arquivo proibido.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
