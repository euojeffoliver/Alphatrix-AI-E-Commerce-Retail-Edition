"""Rotas da fundacao Retail Edition: configuracoes da loja, RBAC staff, vinculos e auditoria."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import AuditLog, User, UserChannelBinding
from app.database.session import get_db
from app.routes.deps import get_app_settings, require_permission, require_website_stepup_2fa
from app.services import rbac_service, store_config_service

router = APIRouter(prefix="/api/v1", tags=["Retail Foundation (Store, RBAC & Audit)"])


class StoreSettingsUpdateRequest(BaseModel):
    store_name: str | None = Field(default=None, min_length=2, max_length=120)
    legal_name: str | None = Field(default=None, max_length=200)
    tagline: str | None = Field(default=None, max_length=200)
    address: str | None = Field(default=None, max_length=500)
    support_channels: str | None = Field(default=None, max_length=500)
    timezone: str | None = Field(default=None, max_length=64)
    business_hours: dict[str, str] | None = None
    showcase_limit: int | None = Field(default=None, ge=1, le=100)
    reservation_ttl_minutes: int | None = Field(default=None, ge=1, le=1440)
    active_theme_slug: str | None = Field(default=None, max_length=64)
    theme_tokens: dict[str, Any] | None = None


class ReservationTimeoutUpdateRequest(BaseModel):
    reservation_ttl_minutes: int = Field(..., ge=1, le=1440)


class StaffCreateRequest(BaseModel):
    full_name: str = Field(..., min_length=2, max_length=150)
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    permissions: list[str] = Field(default_factory=list)


class StaffPermissionsUpdateRequest(BaseModel):
    permissions: list[str] = Field(default_factory=list)


class WhatsAppManagerBindingRequest(BaseModel):
    user_id: int = Field(..., ge=1)
    whatsapp_phone: str = Field(..., min_length=8, max_length=32)
    can_manage_catalog: bool = True
    can_approve_publish: bool = False


@router.get(
    "/store/config",
    summary="Public non-secret storefront branding, schedule, and theme tokens",
)
def get_public_store_config(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    return store_config_service.get_store_settings_snapshot(db, settings=settings)


@router.put(
    "/admin/store/settings",
    summary="Update store identity, hours, showcase limit, and theme (RBAC: store.manage + 2FA)",
)
def put_store_settings(
    payload: StoreSettingsUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_website_stepup_2fa),
) -> dict[str, Any]:
    return store_config_service.update_store_settings(
        db,
        payload=payload.model_dump(exclude_none=True),
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.put(
    "/admin/store/reservation-timeout",
    summary="Update avulso reservation timeout in minutes (RBAC: store.manage)",
)
def put_reservation_timeout_settings(
    payload: ReservationTimeoutUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_permission("store.manage")),
) -> dict[str, Any]:
    return store_config_service.update_store_settings(
        db,
        payload={"reservation_ttl_minutes": payload.reservation_ttl_minutes},
        actor_user=actor,
        settings=settings,
        request_id=getattr(request.state, "request_id", None),
    )


@router.get(
    "/admin/audit-logs",
    summary="List immutable audit log records (RBAC: audit.read)",
)
def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=200),
    action: str | None = Query(default=None, max_length=80),
    entity_type: str | None = Query(default=None, max_length=64),
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("audit.read")),
) -> dict[str, Any]:
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
    if action:
        stmt = stmt.where(AuditLog.action == action.strip())
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type.strip())
    rows = db.scalars(stmt.limit(limit)).all()
    return {
        "items": [
            {
                "id": row.id,
                "actor_user_id": row.actor_user_id,
                "actor_role": row.actor_role,
                "actor_channel": row.actor_channel,
                "actor_identifier": row.actor_identifier,
                "action": row.action,
                "entity_type": row.entity_type,
                "entity_id": row.entity_id,
                "before_json": row.before_json,
                "after_json": row.after_json,
                "request_id": row.request_id,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]
    }


@router.get(
    "/admin/staff",
    summary="List panel users, permissions, and verified WhatsApp manager bindings (RBAC: users.manage)",
)
def list_panel_users(
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("users.manage")),
) -> dict[str, Any]:
    users = db.scalars(
        select(User)
        .where(User.role.in_(tuple(rbac_service.PANEL_ROLES)))
        .order_by(User.id.asc())
    ).all()
    bindings = db.scalars(select(UserChannelBinding).order_by(UserChannelBinding.id.asc())).all()
    return {
        "users": [
            {
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "role": u.role,
                "is_active": u.is_active,
                "permissions": sorted(rbac_service.get_effective_permissions(u)),
                "totp_verified": bool(u.totp_verified),
            }
            for u in users
        ],
        "whatsapp_bindings": [
            {
                "id": b.id,
                "user_id": b.user_id,
                "channel": b.channel,
                "external_id_e164": b.external_id_e164,
                "can_manage_catalog": b.can_manage_catalog,
                "can_approve_publish": b.can_approve_publish,
                "is_verified": b.is_verified,
            }
            for b in bindings
        ],
        "assignable_staff_permissions": sorted(rbac_service.STAFF_ASSIGNABLE_PERMISSIONS),
    }


@router.post(
    "/admin/staff",
    status_code=status.HTTP_201_CREATED,
    summary="Create a staff account with granular backend permissions (RBAC: users.manage)",
)
def create_staff_account(
    payload: StaffCreateRequest,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    actor: User = Depends(require_permission("users.manage")),
) -> dict[str, Any]:
    staff = rbac_service.create_staff_user(
        db,
        full_name=payload.full_name,
        email=payload.email,
        password=payload.password,
        permissions=payload.permissions,
        actor_user=actor,
        settings=settings,
    )
    return {
        "id": staff.id,
        "email": staff.email,
        "full_name": staff.full_name,
        "role": staff.role,
        "permissions": sorted(rbac_service.get_effective_permissions(staff)),
    }


@router.patch(
    "/admin/staff/{user_id}/permissions",
    summary="Update granular permissions for an existing staff account (RBAC: users.manage)",
)
def patch_staff_permissions(
    user_id: int,
    payload: StaffPermissionsUpdateRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("users.manage")),
) -> dict[str, Any]:
    updated = rbac_service.update_staff_permissions(
        db,
        target_user_id=user_id,
        permissions=payload.permissions,
        actor_user=actor,
    )
    return {
        "id": updated.id,
        "email": updated.email,
        "role": updated.role,
        "permissions": sorted(rbac_service.get_effective_permissions(updated)),
    }


@router.get(
    "/admin/staff/whatsapp-binding",
    summary="List verified WhatsApp manager channel bindings (RBAC: users.manage)",
)
def list_whatsapp_bindings(
    db: Session = Depends(get_db),
    _actor: User = Depends(require_permission("users.manage")),
) -> dict[str, Any]:
    rows = list(db.scalars(select(UserChannelBinding).order_by(UserChannelBinding.id.asc())).all())
    return {
        "items": [
            {
                "id": b.id,
                "user_id": b.user_id,
                "channel": b.channel,
                "external_id_e164": b.external_id_e164,
                "can_manage_catalog": b.can_manage_catalog,
                "can_approve_publish": b.can_approve_publish,
                "is_verified": b.is_verified,
            }
            for b in rows
        ]
    }


@router.post(
    "/admin/staff/whatsapp-binding",
    status_code=status.HTTP_201_CREATED,
    summary="Bind a verified WhatsApp E.164 phone to an authorized manager/staff user (RBAC: users.manage)",
)
def upsert_whatsapp_binding(
    payload: WhatsAppManagerBindingRequest,
    db: Session = Depends(get_db),
    actor: User = Depends(require_permission("users.manage")),
) -> dict[str, Any]:
    binding = rbac_service.upsert_whatsapp_manager_binding(
        db,
        user_id=payload.user_id,
        whatsapp_phone=payload.whatsapp_phone,
        can_manage_catalog=payload.can_manage_catalog,
        can_approve_publish=payload.can_approve_publish,
        actor_user=actor,
    )
    return {
        "id": binding.id,
        "user_id": binding.user_id,
        "channel": binding.channel,
        "external_id_e164": binding.external_id_e164,
        "can_manage_catalog": binding.can_manage_catalog,
        "can_approve_publish": binding.can_approve_publish,
        "is_verified": binding.is_verified,
    }
