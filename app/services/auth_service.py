"""Servico de autenticacao, cadastro e gerenciamento de contas."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Customer, User
from app.exceptions import AuthenticationError, AuthorizationError, DomainValidationError
from app.schemas.auth import AdminSetupRequest, UserRegisterRequest
from app.services.security import hash_password, verify_password


def register_customer(db: Session, payload: UserRegisterRequest) -> User:
    """Register a new customer user along with their linked Customer profile."""
    existing = db.scalar(select(User).where(User.email == payload.email))
    if existing is not None:
        raise DomainValidationError(
            "An account with this email already exists",
            details={"field": "email"},
        )

    user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        role="customer",
        is_active=True,
    )
    try:
        db.add(user)
        db.flush()

        customer = Customer(
            user_id=user.id,
            name=payload.full_name,
            email=payload.email,
            phone=payload.phone,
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
            "An account with this email already exists",
            details={"field": "email"},
        )
    db.refresh(user)
    return user


def authenticate_user(db: Session, *, email: str, password: str) -> User:
    """Authenticate credentials and return active User or raise AuthenticationError."""
    normalized_email = email.strip().lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    if user is None or not verify_password(password, user.password_hash):
        raise AuthenticationError("Invalid email or password")

    if not user.is_active:
        raise AuthenticationError("This account is inactive")

    return user


def get_active_user_by_id(db: Session, user_id: int) -> User | None:
    """Return an active User by ID or None."""
    user = db.get(User, user_id)
    if user is None or not user.is_active:
        return None
    return user


def has_admin_user(db: Session) -> bool:
    """Return True when at least one administrator account already exists."""
    return int(db.scalar(select(func.count(User.id)).where(User.role == "admin")) or 0) > 0


def setup_initial_admin(db: Session, payload: AdminSetupRequest) -> User:
    """Create the first administrator account; blocked permanently once an admin exists."""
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

    admin_user = User(
        email=payload.email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name,
        role="admin",
        is_active=True,
    )
    try:
        db.add(admin_user)
        db.flush()
        admin_ids = db.scalars(
            select(User.id).where(User.role == "admin").order_by(User.id.asc())
        ).all()
        if len(admin_ids) > 1 or (admin_ids and admin_ids[0] != admin_user.id):
            db.rollback()
            raise AuthorizationError(
                "Configuração inicial já concluída: já existe uma conta administrativa cadastrada."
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
    """Optionally create the first admin from ADMIN_EMAIL/ADMIN_PASSWORD without demo data."""
    email = (settings.admin_email or "").strip().lower()
    password = settings.admin_password.get_secret_value() if settings.admin_password else ""
    if not email or not password or has_admin_user(db):
        return None

    payload = AdminSetupRequest(
        email=email,
        password=password,
        full_name="Administrador AKITEM",
    )
    return setup_initial_admin(db, payload)
