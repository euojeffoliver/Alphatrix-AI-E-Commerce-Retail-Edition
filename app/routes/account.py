"""Rotas da conta do cliente: WhatsApp da conta, avaliacao de produto e lembretes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import User
from app.database.session import get_db
from app.exceptions import DomainValidationError
from app.routes.auth import confirm_open_session, notify_account_change_later
from app.routes.deps import (
    attempt_store,
    audit_context,
    get_app_settings,
    get_current_user,
    refuse_while_waiting,
    require_fresh_second_factor,
)
from app.services import account_access, review_service
from app.services.marketing_consent import set_consent
from app.services.security import verify_password
from app.services.totp_service import clear_failed_attempts, record_failed_attempt

router = APIRouter(prefix="/api/v1/account", tags=["Customer Account"])


class ReviewRequest(BaseModel):
    product_id: int = Field(..., gt=0)
    rating: int = Field(..., ge=1, le=5)
    comment: str | None = Field(default=None, max_length=600)


class ConsentRequest(BaseModel):
    accept: bool


class PhoneStartRequest(BaseModel):
    phone: str | None = Field(default=None, min_length=10, max_length=32)
    # Exigidos so para trocar um numero que ja foi confirmado
    password: str | None = Field(default=None, max_length=128)
    code: str | None = Field(default=None, min_length=6, max_length=24)


class PhoneConfirmRequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=24)


def _require_password_and_2fa(
    request: Request, db: Session, settings: Settings, user: User, payload: PhoneStartRequest
) -> None:
    # Quem entra pelo WhatsApp ja provou o numero atual para abrir esta sessao; o antigo recebe um aviso
    with_app = account_access.uses_authenticator(user)
    if not payload.password or (with_app and not payload.code):
        needed = "a sua senha e o código do 2FA" if with_app else "a sua senha"
        raise DomainValidationError(f"Para trocar o número, digite {needed}.")
    scope = f"login:{user.email}"
    store = attempt_store(request, settings)
    refuse_while_waiting(scope, store)
    if not verify_password(payload.password, user.password_hash):
        record_failed_attempt(scope, **store)
        raise DomainValidationError("Senha errada.")
    clear_failed_attempts(scope, **store)
    if with_app:
        require_fresh_second_factor(request, db, settings, user, payload.code or "")


@router.post("/phone")
def start_phone(
    payload: PhoneStartRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    if user.phone_verified_at is not None:
        if not payload.phone:
            raise DomainValidationError("Informe o número novo com DDD.")
        _require_password_and_2fa(request, db, settings, user, payload)
    return account_access.start_phone_check(
        db,
        settings,
        user=user,
        phone=payload.phone,
        transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )


@router.post("/phone/resend")
def resend_phone(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    phone = account_access.pending_phone(db, user)
    if not phone:
        raise DomainValidationError("Informe o número de novo.")
    return account_access.start_phone_check(
        db,
        settings,
        user=user,
        phone=phone,
        transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )


@router.post("/phone/confirm")
def confirm_phone(
    payload: PhoneConfirmRequest,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(get_current_user),
) -> dict[str, Any]:
    previous, current = account_access.confirm_phone(
        db, settings, user=user, code=payload.code, audit=audit_context(request)
    )
    confirm_open_session(request, response, db, settings, user)
    if previous and previous != current:
        background.add_task(
            notify_account_change_later,
            request,
            user.email,
            previous,
            "O WhatsApp da sua conta foi trocado.",
        )
    return {"confirmed": True, "phone": account_access.mask_phone(current)}


@router.post("/reviews", status_code=status.HTTP_201_CREATED)
def send_review(
    payload: ReviewRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, Any]:
    review = review_service.create_review(
        db, user=user, product_id=payload.product_id, rating=payload.rating, comment=payload.comment
    )
    return {"id": review.id, "status": review.status}


@router.put("/marketing-consent")
def save_consent(
    payload: ConsentRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)
) -> dict[str, bool]:
    return {"accept": set_consent(db, user=user, accept=payload.accept)}
