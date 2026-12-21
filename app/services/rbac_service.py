"""Servico de RBAC granular, papeis administrativos e vinculo de gestores no WhatsApp."""

from __future__ import annotations

from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.core.audit import record_audit_log
from app.database.models import User, UserChannelBinding
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.schemas.auth import AdminSetupRequest
from app.services.security import encrypt_secret, hash_password
from app.services.totp_service import generate_totp_secret
from app.services.wuzapi_service import normalize_whatsapp_phone

ADMIN_ROLES: Final[frozenset[str]] = frozenset({"admin", "company_admin", "super_admin"})
PANEL_ROLES: Final[frozenset[str]] = frozenset({"admin", "company_admin", "super_admin", "staff"})

ALL_PERMISSIONS: Final[frozenset[str]] = frozenset(
    {
        "catalog.read",
        "catalog.write",
        "catalog.publish_whatsapp",
        "website.manage",
        "rag.manage",
        "operations.read",
        "operations.write",
        "integrations.manage",
        "users.manage",
        "audit.read",
        "store.manage",
        "platform.manage",
    }
)

STAFF_ASSIGNABLE_PERMISSIONS: Final[frozenset[str]] = ALL_PERMISSIONS - {"platform.manage", "users.manage"}


def is_admin_role(role: str | None) -> bool:
    """Retorna True para papeis administrativos completos (compatível com legado 'admin')."""
    return (role or "").strip().lower() in ADMIN_ROLES


def is_panel_role(role: str | None) -> bool:
    """Retorna True para usuarios com acesso autenticado ao painel administrativo."""
    return (role or "").strip().lower() in PANEL_ROLES


def normalize_permissions(permissions: list[str] | tuple[str, ...]) -> list[str]:
    """Filtra e ordena permissoes validas removendo duplicidades ou valores desconhecidos."""
    valid: list[str] = []
    seen: set[str] = set()
    for raw in permissions:
        perm = str(raw).strip()
        if perm not in ALL_PERMISSIONS:
            raise DomainValidationError(
                f"Permissão desconhecida: '{perm}'.",
                details={"allowed": sorted(ALL_PERMISSIONS)},
            )
        if perm not in seen:
            seen.add(perm)
            valid.append(perm)
    return sorted(valid)


def get_effective_permissions(user: User) -> set[str]:
    """Resolve permissoes efetivas de um usuario ativo no backend."""
    role = (user.role or "").strip().lower()
    if role == "super_admin":
        return set(ALL_PERMISSIONS)
    if role in {"admin", "company_admin"}:
        return set(ALL_PERMISSIONS - {"platform.manage"})
    if role == "staff":
        raw = list(getattr(user, "permissions_json", None) or [])
        return {p for p in raw if p in STAFF_ASSIGNABLE_PERMISSIONS}
    return set()


def user_has_permission(user: User, permission: str) -> bool:
    """Valida se o usuario ativo possui a permissao solicitada."""
    if not user.is_active:
        return False
    return permission in get_effective_permissions(user)


def create_staff_user(
    db: Session,
    *,
    full_name: str,
    email: str,
    password: str,
    permissions: list[str],
    actor_user: User,
    settings: Settings | None = None,
) -> User:
    """Cria conta staff com permissoes limitadas e registro em AuditLog."""
    resolved = settings or get_settings()
    validated_pw = AdminSetupRequest.validate_password_strength(password)
    normalized_email = email.strip().lower()
    if db.scalar(select(User.id).where(User.email == normalized_email)) is not None:
        raise DomainValidationError("Já existe uma conta cadastrada com este e-mail.")

    cleaned_perms = normalize_permissions(permissions)
    forbidden_for_staff = set(cleaned_perms) - STAFF_ASSIGNABLE_PERMISSIONS
    if forbidden_for_staff:
        raise DomainValidationError(
            f"Permissões restritas não atribuíveis a staff: {sorted(forbidden_for_staff)}"
        )

    staff = User(
        email=normalized_email,
        password_hash=hash_password(validated_pw),
        full_name=full_name.strip(),
        role="staff",
        permissions_json=cleaned_perms,
        is_active=True,
        totp_secret_enc=encrypt_secret(generate_totp_secret(), resolved),
        totp_verified=False,
    )
    db.add(staff)
    db.flush()
    record_audit_log(
        db,
        action="staff.created",
        entity_type="user",
        entity_id=staff.id,
        actor_user=actor_user,
        after_data={"email": staff.email, "role": staff.role, "permissions": cleaned_perms},
    )
    db.commit()
    db.refresh(staff)
    return staff


def update_staff_permissions(
    db: Session,
    *,
    target_user_id: int,
    permissions: list[str],
    actor_user: User,
) -> User:
    """Atualiza permissoes de uma conta staff existente com trilha de auditoria."""
    target = db.get(User, target_user_id)
    if target is None:
        raise ResourceNotFoundError("Usuário não encontrado.")
    if target.role != "staff":
        raise DomainValidationError("Somente contas com papel 'staff' usam lista granular editável.")

    cleaned_perms = normalize_permissions(permissions)
    forbidden = set(cleaned_perms) - STAFF_ASSIGNABLE_PERMISSIONS
    if forbidden:
        raise DomainValidationError(
            f"Permissões restritas não atribuíveis a staff: {sorted(forbidden)}"
        )
    before_perms = list(target.permissions_json or [])
    target.permissions_json = cleaned_perms
    record_audit_log(
        db,
        action="staff.permissions_updated",
        entity_type="user",
        entity_id=target.id,
        actor_user=actor_user,
        before_data={"permissions": before_perms},
        after_data={"permissions": cleaned_perms},
    )
    db.commit()
    db.refresh(target)
    return target


def upsert_whatsapp_manager_binding(
    db: Session,
    *,
    user_id: int,
    whatsapp_phone: str,
    can_manage_catalog: bool,
    can_approve_publish: bool,
    actor_user: User,
) -> UserChannelBinding:
    """Vincula numero WhatsApp E.164 verificado a um gestor autorizado."""
    target_user = db.get(User, user_id)
    if target_user is None or not target_user.is_active:
        raise ResourceNotFoundError("Usuário gestor não encontrado ou inativo.")
    if not is_panel_role(target_user.role):
        raise DomainValidationError("Apenas contas staff ou admin podem ser vinculadas como gestoras.")

    phone_e164 = normalize_whatsapp_phone(whatsapp_phone)
    existing = db.scalar(
        select(UserChannelBinding).where(
            UserChannelBinding.channel == "whatsapp",
            UserChannelBinding.external_id_e164 == phone_e164,
        )
    )
    if existing is None:
        binding = UserChannelBinding(
            user_id=target_user.id,
            channel="whatsapp",
            external_id_e164=phone_e164,
            can_manage_catalog=can_manage_catalog,
            can_approve_publish=can_approve_publish,
            is_verified=True,
        )
        db.add(binding)
        db.flush()
    else:
        existing.user_id = target_user.id
        existing.can_manage_catalog = can_manage_catalog
        existing.can_approve_publish = can_approve_publish
        existing.is_verified = True
        binding = existing

    record_audit_log(
        db,
        action="channel_binding.upserted",
        entity_type="user_channel_binding",
        entity_id=binding.id,
        actor_user=actor_user,
        after_data={
            "user_id": target_user.id,
            "external_id_e164": phone_e164,
            "can_manage_catalog": can_manage_catalog,
            "can_approve_publish": can_approve_publish,
        },
    )
    db.commit()
    db.refresh(binding)
    return binding
