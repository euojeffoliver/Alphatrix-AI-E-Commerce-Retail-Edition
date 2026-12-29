"""Codigos de acesso pelo WhatsApp: entrar, confirmar telefone, trocar a senha esquecida e redefinir a conta.

Regras: o codigo vale 10 minutos e uma vez, e o banco guarda so o HMAC dele. O cliente entra com a senha e
este codigo, porque quem compra pelo celular nao consegue ler um QR Code na propria tela. O painel continua no
aplicativo autenticador: quem segura o celular da loja consegue ler a mensagem enviada.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import AccountCode, Customer, NotificationRecipient, StaffAccessCode, User
from app.exceptions import AlphatrixBaseError, AuthorizationError, DomainValidationError
from app.services.mercadopago_account import as_utc
from app.services.notice_pace import is_paced
from app.services.owner_alerts import send_account_email
from app.services.password_policy import validate_password
from app.services.rbac_service import is_admin_role, is_panel_role
from app.services.security import encrypt_secret, hash_password
from app.services.store_config_service import get_store_settings_snapshot
from app.services.totp_service import generate_totp_secret
from app.services.whatsapp_cloud_service import build_whatsapp_sender
from app.services.wuzapi_service import (
    normalize_whatsapp_phone,
    sync_wuzapi_session_before_send,
)

logger = logging.getLogger(__name__)

CodeOwner = User | NotificationRecipient

CODE_TTL = timedelta(minutes=10)
RESEND_AFTER = timedelta(seconds=60)
MAX_SENDS = 5
SEND_WINDOW = timedelta(hours=1)
MAX_ATTEMPTS = 5
# Cadastro em massa nao pode fazer o WhatsApp da loja escrever para numeros desconhecidos sem parar
_NEW_NUMBERS_LIMIT, _NEW_NUMBERS_WINDOW = 30, timedelta(minutes=10)


class CodeLimitError(DomainValidationError):
    """Pediu codigo cedo demais ou vezes demais."""


def mask_phone(phone: str | None) -> str | None:
    return f"final {phone[-4:]}" if phone else None


def _digest(settings: Settings, owner_id: int, purpose: str, code: str) -> str:
    # HMAC com a chave do servidor: 6 numeros com hash simples seriam descobertos em segundos
    message = f"account-code-v1:{owner_id}:{purpose}:{code}".encode()
    key = settings.secret_key.get_secret_value().encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _slot(owner: CodeOwner, purpose: str) -> tuple[type[AccountCode] | type[StaffAccessCode], dict[str, Any]]:
    """Onde fica o codigo: a pessoa da equipe nao tem conta, so o numero cadastrado nos avisos."""
    if isinstance(owner, NotificationRecipient):
        return StaffAccessCode, {"recipient_id": owner.id}
    return AccountCode, {"user_id": owner.id, "purpose": purpose}


def _get_code(db: Session, owner: CodeOwner, purpose: str) -> AccountCode | StaffAccessCode | None:
    model, key = _slot(owner, purpose)
    return db.scalar(
        select(model)
        .filter_by(**key)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def issue_code(
    db: Session,
    settings: Settings,
    *,
    owner: CodeOwner,
    purpose: str,
    destination: str | None,
    limited: bool = True,
) -> str:
    """Gera um codigo novo, que substitui o anterior, e faz commit."""
    now = utc_now()
    row = _get_code(db, owner, purpose)
    code = f"{secrets.randbelow(1_000_000):06d}"
    if row is None:
        model, key = _slot(owner, purpose)
        row = model(**key, sends=0, window_started_at=now, last_sent_at=now)
        db.add(row)
    else:
        if as_utc(row.window_started_at) + SEND_WINDOW <= now:
            row.window_started_at, row.sends = now, 0
        elif limited:
            wait = as_utc(row.last_sent_at) + RESEND_AFTER - now
            # Numero corrigido nao espera, mas conta no limite por hora
            if wait > timedelta(0) and row.destination == destination:
                raise CodeLimitError(
                    f"Aguarde {int(wait.total_seconds()) + 1} segundos para pedir outro código."
                )
            if row.sends >= MAX_SENDS:
                raise CodeLimitError(
                    f"Já enviamos {MAX_SENDS} códigos. Tente de novo em 1 hora ou fale com o suporte da loja."
                )
    row.code_hash = _digest(settings, owner.id, purpose, code)
    row.destination = destination
    row.expires_at = now + CODE_TTL
    row.attempts = 0
    row.sends += 1
    row.last_sent_at = now
    try:
        db.commit()
    except IntegrityError as exc:
        # Dois pedidos ao mesmo tempo: vale o primeiro
        db.rollback()
        raise CodeLimitError("Aguarde 60 segundos para pedir outro código.") from exc
    return code


def check_code(
    db: Session, settings: Settings, *, owner: CodeOwner, purpose: str, code: str, consume: bool = True
) -> AccountCode | StaffAccessCode | None:
    """Confere o codigo contando a tentativa antes de comparar, para pedidos paralelos nao escaparem."""
    model, key = _slot(owner, purpose)
    counted = db.execute(
        update(model)
        .filter_by(**key)
        .where(model.attempts < MAX_ATTEMPTS, model.expires_at > utc_now())
        .values(attempts=model.attempts + 1)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if counted.rowcount != 1:
        return None
    row = _get_code(db, owner, purpose)
    digest = _digest(settings, owner.id, purpose, "".join(ch for ch in code if ch.isdigit()))
    if row is None or not hmac.compare_digest(row.code_hash, digest):
        db.rollback()
        return None
    if consume:
        used = db.execute(
            update(model)
            .where(model.id == row.id, model.code_hash == digest, model.expires_at > utc_now())
            # A linha fica para manter a contagem de envios da ultima hora
            .values(expires_at=utc_now())
            .execution_options(synchronize_session=False)
        )
        if used.rowcount != 1:
            db.rollback()
            return None
    else:
        row.attempts = 0
    db.commit()
    return row


def discard_codes(db: Session, user_id: int, *purposes: str) -> None:
    """Apaga os codigos pendentes da pessoa. Nao faz commit."""
    stmt = delete(AccountCode).where(AccountCode.user_id == user_id)
    if purposes:
        stmt = stmt.where(AccountCode.purpose.in_(purposes))
    db.execute(stmt.execution_options(synchronize_session=False))


def _store_name(db: Session, settings: Settings) -> str:
    return str(get_store_settings_snapshot(db, settings=settings)["store_name"])


def build_code_message(store_name: str, code: str) -> str:
    return (
        f"*{store_name}*\n"
        f"Seu código é *{code[:3]} {code[3:]}*\n"
        "Vale por 10 minutos. Não passe para ninguém.\n"
        "Se não foi você que pediu, ignore esta mensagem."
    )


def _send_whatsapp(
    db: Session,
    settings: Settings,
    *,
    phone: str,
    body: str,
    transport: httpx.BaseTransport | None,
    any_channel: bool = False,
) -> bool:
    """Envia direto pelo WhatsApp da loja, sem historico nem fila: o codigo nao pode ficar gravado.

    `any_channel` usa o mesmo canal dos avisos da equipe, inclusive a API oficial.
    """
    try:
        client, cfg = build_whatsapp_sender(db, settings, transport=transport, allow_cloud=any_channel)
        is_wuzapi = getattr(client, "provider", "wuzapi") == "wuzapi"
        if client is None or (is_wuzapi and not sync_wuzapi_session_before_send(db, client, cfg)):
            db.commit()
            return False
        db.commit()
        client.send_text_message(phone=phone, body=body)
    except (AlphatrixBaseError, httpx.HTTPError, OSError, ValueError) as exc:
        db.rollback()
        logger.warning("Envio de codigo ou aviso da conta falhou (%s)", type(exc).__name__)
        return False
    return True


def send_code(
    db: Session,
    settings: Settings,
    *,
    phone: str,
    code: str,
    transport: httpx.BaseTransport | None = None,
    any_channel: bool = False,
) -> bool:
    body = build_code_message(_store_name(db, settings), code)
    return _send_whatsapp(db, settings, phone=phone, body=body, transport=transport, any_channel=any_channel)


def notify_account_change(
    db: Session,
    settings: Settings,
    *,
    email: str,
    phone: str | None,
    what: str,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Avisa o dono da conta por e-mail e WhatsApp. Uma falha aqui nunca desfaz a mudanca."""
    store = _store_name(db, settings)
    body = f"{what}\nSe não foi você, fale com a loja agora."
    send_account_email(settings, to=email, subject=f"{store}: aviso da sua conta", body=body)
    if not phone:
        return
    if is_paced(settings):
        # Import tardio: os avisos dependem de modulos que usam a conta
        from app.services.staff_notifications import notify_customer

        try:
            notify_customer(
                db, settings, phone=phone, name=None, event_type="account_change", reference_code="CONTA", message=body,
                wuzapi_transport=transport,
            )
        except (AlphatrixBaseError, SQLAlchemyError) as exc:
            db.rollback()
            logger.warning("Envio de codigo ou aviso da conta falhou (%s)", type(exc).__name__)
        return
    _send_whatsapp(db, settings, phone=phone, body=f"*{store}*\n{body}", transport=transport)


# Entrar com o codigo do WhatsApp


@dataclass(frozen=True)
class SignInCode:
    """Por onde o codigo de entrada saiu. `channel` vazio: nao saiu por lugar nenhum."""

    channel: str | None
    hint: str | None = None
    resend_after: int = 0


def uses_authenticator(user: User) -> bool:
    """O painel sempre usa o aplicativo autenticador. O cliente, so se ja tinha ativado um."""
    return is_panel_role(user.role) or bool(user.totp_verified and user.totp_secret_enc)


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return f"{name[:2]}***@{domain}"


def _too_many_new_numbers(db: Session, user: User) -> bool:
    if user.phone_verified_at is not None:
        return False
    recent = db.scalar(
        select(func.count(AccountCode.id))
        .join(User, User.id == AccountCode.user_id)
        .where(
            AccountCode.purpose == "verify_phone",
            AccountCode.last_sent_at > utc_now() - _NEW_NUMBERS_WINDOW,
            User.phone_verified_at.is_(None),
            User.id != user.id,
        )
    )
    return (recent or 0) >= _NEW_NUMBERS_LIMIT


def _code_still_good(db: Session, user: User) -> SignInCode | None:
    """Quem volta para a tela de entrar logo depois usa o codigo que acabou de receber."""
    row = _get_code(db, user, "verify_phone")
    now = utc_now()
    good = (
        row is not None
        and row.attempts < MAX_ATTEMPTS
        and as_utc(row.expires_at) > now
        and row.destination in {None, user.phone}
    )
    if row is None or not good:
        return None
    wait = max(0, int((as_utc(row.last_sent_at) + RESEND_AFTER - now).total_seconds()) + 1)
    by_phone = row.destination is not None
    return SignInCode(
        "whatsapp" if by_phone else "email", mask_phone(user.phone) if by_phone else _mask_email(user.email), wait
    )


def send_sign_in_code(
    db: Session, settings: Settings, *, user: User, transport: httpx.BaseTransport | None = None
) -> SignInCode:
    """Manda o codigo pelo WhatsApp e, se ele estiver fora do ar, pelo e-mail da conta."""
    try:
        code = issue_code(db, settings, owner=user, purpose="verify_phone", destination=user.phone)
    except CodeLimitError:
        db.rollback()
        if (ready := _code_still_good(db, user)) is not None:
            return ready
        raise
    blocked = _too_many_new_numbers(db, user)
    if (
        user.phone
        and not blocked
        and send_code(db, settings, phone=user.phone, code=code, transport=transport, any_channel=True)
    ):
        return SignInCode("whatsapp", mask_phone(user.phone), RESEND_AFTER.seconds)
    logger.warning(
        "Envio de codigo de entrada pelo WhatsApp nao aconteceu (%s)",
        "muitos cadastros seguidos" if blocked else "WhatsApp da loja fora do ar",
    )
    store = _store_name(db, settings)
    body = build_code_message(store, code).replace("*", "")
    if send_account_email(settings, to=user.email, subject=f"{store}: seu código de acesso", body=body):
        # Sem destino, o codigo prova o e-mail, e nao o WhatsApp
        db.execute(
            update(AccountCode)
            .where(AccountCode.user_id == user.id, AccountCode.purpose == "verify_phone")
            .values(destination=None)
        )
        db.commit()
        return SignInCode("email", _mask_email(user.email), RESEND_AFTER.seconds)
    # O codigo que nao saiu nao pode contar no limite de envios
    discard_codes(db, user.id, "verify_phone")
    db.commit()
    return SignInCode(None)


def confirm_sign_in_code(db: Session, settings: Settings, *, user: User, code: str) -> bool:
    """Confere o codigo de entrada. O que chegou pelo WhatsApp tambem confirma o numero da conta."""
    row = check_code(db, settings, owner=user, purpose="verify_phone", code=code)
    # Codigo pedido para trocar de numero nao abre a conta
    if row is None or row.destination not in {None, user.phone}:
        return False
    if row.destination and user.phone_verified_at is None:
        user.phone_verified_at = utc_now()
        db.commit()
    return True


def correct_new_phone(db: Session, *, user: User, phone: str) -> None:
    """Numero digitado errado no cadastro. So antes de confirmar: depois, a troca exige a senha."""
    if user.phone_verified_at is not None:
        raise DomainValidationError("Este WhatsApp já foi confirmado. Para trocar, entre na conta.")
    previous, user.phone = user.phone, normalize_whatsapp_phone(phone)
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is not None and customer.phone in {None, previous}:
        customer.phone = user.phone
    db.commit()


# Telefone da conta


def start_phone_check(
    db: Session,
    settings: Settings,
    *,
    user: User,
    phone: str | None,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Manda o codigo para o numero novo. O numero so passa a valer depois de confirmado."""
    destination = normalize_whatsapp_phone(phone) if phone else user.phone
    if not destination:
        raise DomainValidationError("Informe o seu WhatsApp com DDD.")
    code = issue_code(db, settings, owner=user, purpose="verify_phone", destination=destination)
    sent = send_code(db, settings, phone=destination, code=code, transport=transport)
    return {"sent": sent, "phone": mask_phone(destination), "resend_after": RESEND_AFTER.seconds}


def pending_phone(db: Session, user: User) -> str | None:
    return db.scalar(
        select(AccountCode.destination).where(
            AccountCode.user_id == user.id, AccountCode.purpose == "verify_phone"
        )
    )


def confirm_phone(
    db: Session, settings: Settings, *, user: User, code: str, audit: dict[str, Any]
) -> tuple[str | None, str]:
    """Confirma o numero e devolve (numero anterior confirmado, numero novo)."""
    row = check_code(db, settings, owner=user, purpose="verify_phone", code=code)
    if row is None or not row.destination:
        raise DomainValidationError("Código errado ou vencido. Confira ou peça outro.")
    previous = user.phone if user.phone_verified_at is not None else None
    user.phone = row.destination
    user.phone_verified_at = utc_now()
    customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
    if customer is not None and not customer.phone:
        customer.phone = user.phone
    # Um codigo de senha enviado ao numero antigo nao pode continuar valendo
    discard_codes(db, user.id, "forgot_password")
    record_audit_log(
        db,
        action="account.phone_confirmed",
        entity_type="user",
        entity_id=user.id,
        actor_user=user,
        actor_channel="web_store",
        after_data={"phone": mask_phone(user.phone)},
        **audit,
    )
    db.commit()
    return previous, user.phone


# Senha esquecida


def find_forgot_account(db: Session, email: str) -> User | None:
    """Conta que pode trocar a senha sozinha. A do ADM fica fora: controla os pagamentos."""
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if (
        user is None
        or not user.is_active
        or is_admin_role(user.role)
        or not user.phone
        or user.phone_verified_at is None
        or (is_panel_role(user.role) and not user.totp_verified)
        or user.access_reset_at is not None
    ):
        return None
    return user


def send_forgot_code(
    db: Session, settings: Settings, *, email: str, transport: httpx.BaseTransport | None = None
) -> None:
    """Roda depois da resposta, para o tempo nao revelar se a conta existe."""
    user = find_forgot_account(db, email)
    if user is None or not user.phone:
        return
    try:
        code = issue_code(
            db, settings, owner=user, purpose="forgot_password", destination=user.phone
        )
    except CodeLimitError:
        db.rollback()
        return
    send_code(db, settings, phone=user.phone, code=code, transport=transport)


def set_new_password(
    db: Session, *, user: User, password: str, action: str, audit: dict[str, Any]
) -> None:
    """Troca a senha; as sessoes abertas caem porque a assinatura delas inclui a senha."""
    try:
        validate_password(password, email=user.email, full_name=user.full_name)
    except ValueError as exc:
        raise DomainValidationError(str(exc)) from exc
    user.password_hash = hash_password(password)
    user.access_reset_at = None
    discard_codes(db, user.id)
    record_audit_log(
        db,
        action=action,
        entity_type="user",
        entity_id=user.id,
        actor_user=user,
        actor_channel="web_store",
        **audit,
    )
    db.commit()


# Redefinicao pelo ADM


def reset_access(
    db: Session,
    settings: Settings,
    *,
    actor: User,
    target: User,
    new_phone: str | None,
    audit: dict[str, Any],
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Apaga senha e 2FA, derruba as sessoes e manda o codigo que libera criar tudo de novo."""
    if target.id == actor.id:
        raise DomainValidationError(
            "Para a sua própria conta, use Trocar o autenticador ou o comando de recuperação no servidor."
        )
    if target.role == "super_admin" and actor.role != "super_admin":
        raise AuthorizationError("Só um super administrador pode redefinir esta conta.")

    previous_phone = target.phone if target.phone_verified_at is not None else None
    if new_phone:
        target.phone = normalize_whatsapp_phone(new_phone)
        target.phone_verified_at = None
    target.password_hash = hash_password(secrets.token_urlsafe(48))
    target.totp_secret_enc = encrypt_secret(generate_totp_secret(), settings)
    target.totp_verified = False
    target.totp_last_step = None
    target.totp_recovery_hashes_json = []
    target.access_reset_at = utc_now()
    discard_codes(db, target.id)
    record_audit_log(
        db,
        action="account.access_reset",
        entity_type="user",
        entity_id=target.id,
        actor_user=actor,
        after_data={
            "email": target.email,
            "phone": mask_phone(target.phone),
            "phone_changed": bool(new_phone),
        },
        **audit,
    )
    # Conta de ADM nunca depende do WhatsApp da loja
    destination = None if is_admin_role(target.role) else target.phone
    code = issue_code(
        db, settings, owner=target, purpose="access_reset", destination=destination, limited=False
    )
    sent = destination is not None and send_code(
        db, settings, phone=destination, code=code, transport=transport
    )
    if not sent and destination is not None:
        # Entregue por ligacao: o codigo nao prova que o WhatsApp cadastrado e da pessoa
        db.execute(
            update(AccountCode)
            .where(AccountCode.user_id == target.id, AccountCode.purpose == "access_reset")
            .values(destination=None)
        )
        db.commit()
    notify_account_change(
        db,
        settings,
        email=target.email,
        phone=previous_phone if new_phone else None,
        what="A loja redefiniu o seu acesso. Para entrar, digite o código que ela passou no lugar da senha. Depois, crie uma senha nova.",
        transport=transport,
    )
    return {
        "sent": sent,
        "phone": mask_phone(destination),
        "code": None if sent else code,
        "expires_minutes": int(CODE_TTL.total_seconds() // 60),
    }


def reset_stamp(user: User) -> str:
    """Identifica esta redefinicao; outra redefinicao invalida o que veio antes."""
    value: datetime | None = user.access_reset_at
    return as_utc(value).isoformat() if value is not None else ""
