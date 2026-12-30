#!/usr/bin/env python3
"""Break-glass CLI para listar admins, resetar 2FA (TOTP) ou redefinir senha sem apagar a loja.

Funciona com a loja ligada ou desligada: o PostgreSQL deste computador e ligado se precisar.

Uso recomendado no terminal do servidor:
  .venv/bin/python scripts/recover_admin.py --list
  .venv/bin/python scripts/recover_admin.py --reset-2fa
  .venv/bin/python scripts/recover_admin.py --reset-password
  .venv/bin/python scripts/recover_admin.py --email admin@loja.com --reset-2fa --reset-password
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sqlalchemy.exc import OperationalError  # noqa: E402

from app.config import BASE_DIR, Settings, get_settings  # noqa: E402
from app.database.models import User  # noqa: E402
from app.database.session import create_database_manager  # noqa: E402
from app.schemas.auth import AdminSetupRequest  # noqa: E402
from app.services.security import encrypt_secret, hash_password  # noqa: E402
from app.services.rbac_service import is_panel_role  # noqa: E402
from app.services.totp_service import generate_totp_secret  # noqa: E402
from scripts import local_postgres  # noqa: E402

STORE_FILE = BASE_DIR / "data" / "alphatrix.db"
LOST_KEY = """[ALPHATRIX] Já existe um banco, mas o .env está sem a SECRET_KEY que o protege.
Isso acontece quando o .env.example é copiado de novo por cima do .env.
- Para manter os dados: coloque de volta o .env anterior.
- Para começar do zero: mova o arquivo data/alphatrix.db para outra pasta e ligue de novo."""

_PLACEHOLDER_PREFIXES = ("change-me", "replace", "sua_chave", "your-", "<")


def _is_placeholder_secret(value: str) -> bool:
    cleaned = value.strip().strip('"').strip("'").lower()
    if len(cleaned) < 16:
        return True
    return any(cleaned.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def would_lock_the_store() -> bool:
    """Ja existe banco e o .env esta sem SECRET_KEY: uma chave nova deixaria os dados ilegiveis."""
    if not STORE_FILE.exists() or not _is_placeholder_secret(os.environ.get("SECRET_KEY", "")):
        return False
    target = BASE_DIR / ".env"
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    values = [line.split("=", 1)[1] for line in lines if line.split("=", 1)[0].strip() == "SECRET_KEY" and "=" in line]
    return all(_is_placeholder_secret(value) for value in values)


def ensure_persistent_secret_key(env_path: Path | None = None) -> bool:
    """Cria o SECRET_KEY no .env se faltar. Sem ele fixo, o 2FA pararia de valer a cada reinicio.

    Devolve True quando criou.
    """
    target = env_path or (BASE_DIR / ".env")
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []

    existing_idx: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_val = stripped.split("=", 1)
        if key.strip() == "SECRET_KEY":
            existing_idx = idx
            if not _is_placeholder_secret(raw_val):
                return False

    new_secret = secrets.token_urlsafe(32)
    entry = f"SECRET_KEY={new_secret}"
    if existing_idx is not None:
        lines[existing_idx] = entry
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Chave persistente gerada localmente para sessões e criptografia 2FA/Wuzapi")
        lines.append(entry)

    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    # O .env ja foi lido com a chave de exemplo; sem isto a loja usaria ela agora e a nova so na proxima vez
    if env_path is None and _is_placeholder_secret(os.environ.get("SECRET_KEY", "")):
        os.environ["SECRET_KEY"] = new_secret
    return True


@dataclass(frozen=True)
class AdminAccountSummary:
    """Resumo seguro de conta para listagem no terminal (sem segredos)."""

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    totp_verified: bool


@dataclass(frozen=True)
class RecoveryResult:
    """Resultado da operação de recuperação no terminal."""

    email: str
    role: str
    reset_2fa_applied: bool
    reset_password_applied: bool


def list_accounts(settings: Settings) -> list[AdminAccountSummary]:
    """Lista contas cadastradas no banco sem expor hashes ou segredos 2FA."""
    db_manager = create_database_manager(settings)
    # No PostgreSQL, quem cria tabela e so o Alembic
    db_manager.init_db(auto_create=db_manager.dialect == "sqlite")
    try:
        with db_manager.session_factory() as db:
            users = db.query(User).order_by(User.id.asc()).all()
            return [
                AdminAccountSummary(
                    id=user.id,
                    email=user.email,
                    full_name=user.full_name,
                    role=user.role,
                    is_active=bool(user.is_active),
                    totp_verified=bool(user.totp_verified),
                )
                for user in users
            ]
    finally:
        db_manager.dispose()


def _select_target_user(users: list[User], email: str | None) -> User:
    if email:
        normalized = email.strip().lower()
        for user in users:
            if user.email.lower() == normalized:
                if not user.is_active:
                    raise ValueError(f"A conta {normalized} está inativa no banco.")
                return user
        raise ValueError(f"Nenhuma conta encontrada com o e-mail '{normalized}'.")

    active_admins = [u for u in users if u.role == "admin" and u.is_active]
    if not active_admins:
        raise ValueError(
            "Nenhum administrador ativo encontrado. Crie o admin inicial em /admin/login."
        )
    if len(active_admins) > 1:
        emails = ", ".join(u.email for u in active_admins)
        raise ValueError(
            f"Há mais de um administrador ativo ({emails}). Informe --email explicitamente."
        )
    return active_admins[0]


def recover_admin_account(
    *,
    settings: Settings,
    email: str | None = None,
    reset_2fa: bool = False,
    reset_password: bool = False,
    new_password: str | None = None,
) -> RecoveryResult:
    """Zera o 2FA, troca a senha ou os dois."""
    if not reset_2fa and not reset_password:
        raise ValueError("Informe ao menos --reset-2fa ou --reset-password.")

    validated_password: str | None = None
    if reset_password:
        if new_password is None:
            raise ValueError("A nova senha é obrigatória quando --reset-password é usado.")
        validated_password = AdminSetupRequest.validate_password_strength(new_password)

    db_manager = create_database_manager(settings)
    # No PostgreSQL, quem cria tabela e so o Alembic
    db_manager.init_db(auto_create=db_manager.dialect == "sqlite")
    try:
        with db_manager.session_factory() as db:
            users = db.query(User).order_by(User.id.asc()).all()
            target = _select_target_user(users, email)

            if reset_2fa:
                # O painel volta ao QR Code no proximo login; o cliente passa a usar o codigo do WhatsApp
                target.totp_secret_enc = encrypt_secret(generate_totp_secret(), settings)
                target.totp_verified = False
                target.totp_last_step = None
                target.totp_recovery_hashes_json = []

            if reset_password and validated_password is not None:
                target.password_hash = hash_password(validated_password)
                # Um Redefinir pendente no painel deixa de valer
                target.access_reset_at = None

            db.add(target)
            db.commit()
            return RecoveryResult(
                email=target.email,
                role=target.role,
                reset_2fa_applied=reset_2fa,
                reset_password_applied=reset_password,
            )
    finally:
        db_manager.dispose()


def _prompt_new_password(use_stdin: bool) -> str:
    if use_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Nova senha (mín. 8 caracteres, com letras e números): ")
    second = getpass.getpass("Confirme a nova senha: ")
    if first != second:
        raise ValueError("As senhas digitadas não conferem.")
    return first


def main(argv: list[str] | None = None) -> int:
    """Recupera o acesso do administrador pelo terminal do servidor, sem tocar em produtos e pedidos."""
    parser = argparse.ArgumentParser(
        description="Recuperação administrativa local ALPHATRIX (sem apagar produtos ou WhatsApp)."
    )
    parser.add_argument("--list", action="store_true", help="Lista contas cadastradas.")
    parser.add_argument(
        "--email",
        default=None,
        help="E-mail da conta alvo (opcional se houver apenas 1 administrador ativo).",
    )
    parser.add_argument(
        "--reset-2fa",
        action="store_true",
        help="Reseta o Google Authenticator e códigos antigos; exibe novo QR no próximo login.",
    )
    parser.add_argument(
        "--reset-password",
        action="store_true",
        help="Redefine a senha da conta escolhida com validação de força.",
    )
    parser.add_argument(
        "--password-stdin",
        action="store_true",
        help="Lê a nova senha de stdin (útil apenas em automação local).",
    )
    args = parser.parse_args(argv)

    if not args.list and not args.reset_2fa and not args.reset_password:
        parser.print_help()
        return 1

    if would_lock_the_store():
        print(LOST_KEY, file=sys.stderr)
        return 3
    created_secret = ensure_persistent_secret_key()
    get_settings.cache_clear()
    settings = get_settings()

    if created_secret:
        print("[ALPHATRIX] SECRET_KEY persistente gravada no .env.")

    # So desliga no fim se foi ligado aqui: com a loja aberta, o banco e dela
    was_running = local_postgres.CLUSTER.exists() and local_postgres.is_running()
    started = local_postgres.start_for(settings.database_url) and not was_running
    try:
        return _run(args, settings)
    except OperationalError:
        print("Erro: o banco de dados não respondeu. Ligue o banco e tente de novo.", file=sys.stderr)
        return 3
    finally:
        if started:
            local_postgres.stop()


def _run(args: argparse.Namespace, settings: Settings) -> int:
    if args.list:
        accounts = list_accounts(settings)
        if not accounts:
            print("Nenhuma conta cadastrada no banco.")
            return 0
        print("ID | Role     | Ativo | 2FA Verificado | E-mail")
        print("---+----------+-------+----------------+------------------------------")
        for acc in accounts:
            ativo = "sim" if acc.is_active else "não"
            waiting = "pendente QR" if is_panel_role(acc.role) else "pelo WhatsApp"
            mfa = "sim" if acc.totp_verified else waiting
            print(f"{acc.id:<2} | {acc.role:<8} | {ativo:<5} | {mfa:<14} | {acc.email}")
        return 0

    new_password: str | None = None
    if args.reset_password:
        try:
            new_password = _prompt_new_password(args.password_stdin)
        except ValueError as exc:
            print(f"Erro: {exc}", file=sys.stderr)
            return 2

    try:
        result = recover_admin_account(
            settings=settings,
            email=args.email,
            reset_2fa=args.reset_2fa,
            reset_password=args.reset_password,
            new_password=new_password,
        )
    except ValueError as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2

    print(f"[ALPHATRIX] Recuperação concluída para {result.email} ({result.role}).")
    if result.reset_password_applied:
        print("- Senha redefinida com sucesso.")
    if result.reset_2fa_applied:
        if is_panel_role(result.role):
            print("- 2FA resetado: no próximo login será exibido um novo QR Code para o Google Authenticator e 8 novos códigos de recuperação.")
        else:
            print("- 2FA resetado: o cliente entra com a senha e o código que chega no WhatsApp dele.")
    print("- Catálogo, PDFs/vetores e configurações Wuzapi foram preservados intactos.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
