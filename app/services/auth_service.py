"""Servico de autenticacao, cadastro e gerenciamento de contas."""

from __future__ import annotations

import hmac
import logging
import threading
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.models import Customer, User
from app.exceptions import AuthenticationError, AuthorizationError, DomainValidationError
from app.schemas.auth import AdminSetupRequest, UserRegisterRequest
from app.services.rbac_service import ADMIN_ROLES
from app.services.security import (
    decrypt_secret,
    encrypt_secret,
    hash_password,
    verify_password,
)
from app.services.task_claims import wait_turn
from app.services.wuzapi_service import normalize_whatsapp_phone
from app.services.totp_service import (
    build_otpauth_uri,
    consume_recovery_code,
    generate_qr_svg_data_uri,
    generate_recovery_codes,
    generate_totp_secret,
    verify_totp_code,
)

logger = logging.getLogger(__name__)

MIN_SETUP_CODE_LENGTH = 12


def prepare_totp_enrollment(
    db: Session,
    *,
    user: User,
    settings: Settings,
    force_new_secret: bool = True,
) -> dict[str, Any]:
    """Configura segredo TOTP criptografado e codigos de recuperacao para ativacao do 2FA."""
    if force_new_secret or not user.totp_secret_enc:
        secret = generate_totp_secret()
        plain_codes, hashed_codes = generate_recovery_codes(count=8)
        user.totp_secret_enc = encrypt_secret(secret, settings)
        user.totp_verified = False
        user.totp_last_step = None
        user.totp_recovery_hashes_json = hashed_codes
        db.commit()
        db.refresh(user)
    else:
        secret = decrypt_secret(user.totp_secret_enc, settings)
        plain_codes, hashed_codes = generate_recovery_codes(count=8)
        user.totp_recovery_hashes_json = hashed_codes
        db.commit()
        db.refresh(user)

    otpauth_uri = build_otpauth_uri(
        secret=secret,
        account_email=user.email,
        issuer=settings.totp_issuer_name,
    )
    qr_data_uri = generate_qr_svg_data_uri(otpauth_uri)
    return {
        "manual_secret": secret,
        "otpauth_uri": otpauth_uri,
        "qr_data_uri": qr_data_uri,
        "recovery_codes": plain_codes,
    }


def verify_user_second_factor(
    db: Session,
    *,
    user: User,
    code: str,
    settings: Settings,
    allow_same_step: bool = False,
) -> bool:
    """Confere o codigo do aplicativo ou um codigo de recuperacao. Cada um so vale uma vez."""
    with _get_user_2fa_lock(user.id):
        if not db.new and not db.dirty and not db.deleted:
            # Encerra eventual snapshot de leitura antigo (WAL) para enxergar consumo concorrente
            db.rollback()
        locked_user = db.scalar(
            select(User)
            .where(User.id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked_user is None:
            return False

        secret = decrypt_secret(locked_user.totp_secret_enc, settings)
        if secret:
            ok, matched_step = verify_totp_code(
                secret,
                code,
                last_used_step=None if allow_same_step else locked_user.totp_last_step,
                valid_window=1,
            )
            if ok:
                if not allow_same_step and matched_step is not None:
                    upd = db.execute(
                        update(User)
                        .where(
                            User.id == locked_user.id,
                            or_(User.totp_last_step.is_(None), User.totp_last_step < matched_step),
                        )
                        .values(totp_last_step=matched_step, totp_verified=True)
                    )
                    if upd.rowcount != 1:
                        db.rollback()
                        return False
                else:
                    locked_user.totp_verified = True
                db.commit()
                db.refresh(locked_user)
                user.totp_last_step = locked_user.totp_last_step
                user.totp_verified = locked_user.totp_verified
                return True

        stored_hashes = list(locked_user.totp_recovery_hashes_json or [])
        rec_ok, remaining = consume_recovery_code(code, stored_hashes)
        if rec_ok:
            locked_user.totp_recovery_hashes_json = remaining
            locked_user.totp_verified = True
            db.commit()
            db.refresh(locked_user)
            user.totp_recovery_hashes_json = locked_user.totp_recovery_hashes_json
            user.totp_verified = locked_user.totp_verified
            return True

        return False


_USER_2FA_LOCKS_GUARD = threading.Lock()
_USER_2FA_LOCKS: dict[int, threading.RLock] = {}


def _get_user_2fa_lock(user_id: int) -> threading.RLock:
    with _USER_2FA_LOCKS_GUARD:
        lock = _USER_2FA_LOCKS.get(user_id)
        if lock is None:
            lock = threading.RLock()
            _USER_2FA_LOCKS[user_id] = lock
        return lock


def register_customer(
    db: Session, payload: UserRegisterRequest, settings: Settings | None = None
) -> User:
    """Cria a conta do cliente e o cadastro de contato dela."""
    existing = db.scalar(select(User).where(User.email == payload.email))
    if existing is not None:
        raise DomainValidationError(
            "Já existe uma conta com este e-mail. Entre ou use Esqueci a senha.",
            details={"field": "email"},
        )

    resolved_settings = settings or get_settings()
    phone = normalize_whatsapp_phone(payload.phone)
    user = User(
        email=payload.email,
        phone=phone,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        role="customer",
        is_active=True,
        totp_secret_enc=encrypt_secret(generate_totp_secret(), resolved_settings),
        totp_verified=False,
    )
    try:
        db.add(user)
        db.flush()

        customer = Customer(
            user_id=user.id,
            name=payload.full_name,
            email=payload.email,
            phone=phone,
            address=payload.address,
            city=payload.city,
            state=payload.state,
            postal_code=payload.postal_code,
        )
        db.add(customer)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise DomainValidationError(
            "Já existe uma conta com este e-mail. Entre ou use Esqueci a senha.",
            details={"field": "email"},
        )
    db.refresh(user)
    return user


_DUMMY_PASSWORD_HASH = hash_password("alphatrix-timing-guard-placeholder")


# Nunca diz qual dos dois errou
LOGIN_ERROR = "Login ou senha errado."


def authenticate_user(db: Session, *, email: str, password: str) -> User:
    """Autentica credenciais em tempo constante, evitando enumeracao de contas por timing ou mensagem."""
    normalized_email = email.strip().lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    candidate_hash = user.password_hash if user is not None else _DUMMY_PASSWORD_HASH
    password_ok = verify_password(password, candidate_hash)
    if user is None or not password_ok or not user.is_active:
        raise AuthenticationError(LOGIN_ERROR)

    return user


def find_user_by_email(db: Session, email: str) -> User | None:
    return db.scalar(select(User).where(User.email == email.strip().lower()))


def get_active_user_by_id(db: Session, user_id: int) -> User | None:
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def has_admin_user(db: Session) -> bool:
    return db.scalar(select(User.id).where(User.role.in_(tuple(ADMIN_ROLES))).limit(1)) is not None


def check_setup_code(settings: Settings, provided: str | None) -> None:
    """Recusa criar o primeiro ADM pela tela sem o codigo guardado no servidor."""
    if not settings.admin_setup_code_required:
        return
    expected = settings.setup_code
    if len(expected) < MIN_SETUP_CODE_LENGTH:
        logger.warning("ADMIN_SETUP_CODE ausente ou curto: a criacao do primeiro ADM pela tela esta bloqueada.")
        raise AuthorizationError(
            "A criação do administrador está bloqueada. Quem instalou a loja precisa definir o código de instalação."
        )
    typed = "".join(ch for ch in (provided or "").upper() if ch.isalnum())
    if not hmac.compare_digest(expected.encode(), typed.encode()):
        logger.warning("Codigo de instalacao incorreto na criacao do primeiro ADM.")
        raise AuthorizationError("Código de instalação incorreto. Confira e tente de novo.")


def setup_initial_admin(
    db: Session, payload: AdminSetupRequest, settings: Settings | None = None
) -> User:
    """Cria o primeiro administrador. Depois dele, este caminho fecha para sempre."""
    wait_turn(db, "first_admin")
    if has_admin_user(db):
        raise AuthorizationError(
            "Configuração inicial já concluída: já existe uma conta administrativa cadastrada."
        )

    existing_email = db.scalar(select(User).where(User.email == payload.email))
    if existing_email is not None:
        raise DomainValidationError(
            "Já existe uma conta cadastrada com este e-mail.",
            details={"field": "email"},
        )

    resolved_settings = settings or get_settings()
    admin_user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        role="admin",
        is_active=True,
        totp_secret_enc=encrypt_secret(generate_totp_secret(), resolved_settings),
        totp_verified=False,
    )
    try:
        db.add(admin_user)
        db.flush()
        admin_ids = db.scalars(
            select(User.id)
            .where(User.role.in_(tuple(ADMIN_ROLES)))
            .order_by(User.id.asc())
        ).all()
        if len(admin_ids) > 1 or (admin_ids and admin_ids[0] != admin_user.id):
            db.rollback()
            raise AuthorizationError(
                "Configuração inicial já concluída: já existe uma conta administrativa cadastrada."
            )
        record_audit_log(
            db,
            action="admin.initial_setup",
            entity_type="user",
            entity_id=admin_user.id,
            actor_user=admin_user,
            after_data={"email": admin_user.email, "role": admin_user.role},
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise DomainValidationError(
            "Já existe uma conta cadastrada com este e-mail.",
            details={"field": "email"},
        )
    db.refresh(admin_user)
    return admin_user


def bootstrap_initial_admin(db: Session, settings: Settings) -> User | None:
    """Cria o primeiro administrador pelo .env, se ADMIN_EMAIL e ADMIN_PASSWORD existirem."""
    email = (settings.admin_email or "").strip().lower()
    password = settings.admin_password.get_secret_value() if settings.admin_password else ""
    if not email or not password or has_admin_user(db):
        return None

    payload = AdminSetupRequest(
        email=email,
        password=password,
        full_name="Administrador ALPHATRIX",
    )
    return setup_initial_admin(db, payload, settings=settings)
