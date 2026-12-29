"""Conta recebedora do Mercado Pago: autorizacao OAuth em andamento e troca com carencia de 24h.

Regra central: enquanto a loja ja tem uma conta conhecida, outra conta so passa a receber 24h depois
de o dono ser avisado. Reconectar a mesma conta (ex.: sair do token colado para o OAuth) e imediato.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import secrets
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import (
    MercadoPagoAccountChange,
    MercadoPagoConnection,
    MercadoPagoOAuthState,
    User,
)
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.services.owner_alerts import notify_owner
from app.services.rbac_service import is_admin_role
from app.services.staff_notifications import CANCEL_ACCOUNT_LINE
from app.services.security import (
    compute_auth_version,
    create_challenge_token,
    decrypt_secret,
    encrypt_secret,
    verify_challenge_token,
)

logger = logging.getLogger(__name__)

ACCOUNT_CHANGE_HOLD = timedelta(hours=24)
# O SQLite devolve datas sem fuso: comparar em Python, como o ORM faz para sincronizar, falharia
_NO_SYNC = {"synchronize_session": False}
_OWNER_ALERT_RETRY = timedelta(minutes=5)
_OAUTH_STATE_TTL = timedelta(minutes=10)
_CANCEL_PURPOSE = "mp_account_change_cancel"
_PRODUCTION_MODES = frozenset({"oauth_production", "production_token"})


def as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def account_label(conn: MercadoPagoConnection) -> str:
    name = conn.collector_nickname or conn.collector_email or "Conta Mercado Pago"
    return " ".join(f"{name} (ID {conn.mp_user_id or 'desconhecido'})".split())[:255]


# state OAuth


def _hash_state(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def create_oauth_state(
    db: Session,
    settings: Settings,
    *,
    user_id: int,
    session_jti: str,
    code_verifier: str,
    redirect_uri: str,
    return_to: str,
    sandbox: bool,
) -> str:
    """Guarda a autorizacao no servidor e devolve o valor aleatorio enviado ao Mercado Pago."""
    now = utc_now()
    db.execute(
        delete(MercadoPagoOAuthState).where(MercadoPagoOAuthState.expires_at < now),
        execution_options=_NO_SYNC,
    )
    state = secrets.token_urlsafe(32)
    db.add(
        MercadoPagoOAuthState(
            state_hash=_hash_state(state),
            user_id=user_id,
            session_jti=session_jti,
            code_verifier_enc=encrypt_secret(code_verifier, settings),
            redirect_uri=redirect_uri,
            return_to=return_to,
            sandbox=sandbox,
            expires_at=now + _OAUTH_STATE_TTL,
        )
    )
    db.commit()
    return state


def consume_oauth_state(
    db: Session, *, state: str, user_id: int, session_jti: str
) -> MercadoPagoOAuthState:
    """Usa o state uma unica vez. O DELETE decide a corrida entre dois callbacks simultaneos."""
    row = db.get(MercadoPagoOAuthState, _hash_state(state))
    if row is None:
        raise AuthorizationError("Parâmetro state do Mercado Pago OAuth inválido ou já utilizado.")
    db.expunge(row)
    claimed = db.execute(
        delete(MercadoPagoOAuthState).where(MercadoPagoOAuthState.state_hash == row.state_hash)
    )
    db.commit()
    if (
        claimed.rowcount != 1
        or as_utc(row.expires_at) < utc_now()
        or row.user_id != user_id
        or not hmac.compare_digest(row.session_jti, session_jti)
    ):
        raise AuthorizationError(
            "A autorização do Mercado Pago expirou ou foi iniciada em outra sessão. Tente de novo."
        )
    return row


# conta que recebe


def get_active_mp_connection(db: Session) -> MercadoPagoConnection | None:
    """Retorna a conexao Mercado Pago ativa da instalacao, se houver."""
    return db.scalar(
        select(MercadoPagoConnection)
        .where(MercadoPagoConnection.is_active.is_(True))
        .order_by(MercadoPagoConnection.id.desc())
    )


def _never_effective_ids() -> Any:
    """Conexoes de trocas em carencia, canceladas ou substituidas: nunca puderam receber."""
    return select(MercadoPagoAccountChange.new_connection_id).where(
        MercadoPagoAccountChange.status != "applied"
    )


def list_known_connections(db: Session) -> list[MercadoPagoConnection]:
    """Contas reais que recebem ou ja receberam: a ativa primeiro, depois a mais recente."""
    return list(
        db.scalars(
            select(MercadoPagoConnection)
            .where(
                MercadoPagoConnection.connection_mode != "local_sandbox",
                MercadoPagoConnection.id.not_in(_never_effective_ids()),
            )
            .order_by(
                MercadoPagoConnection.is_active.desc(),
                MercadoPagoConnection.updated_at.desc(),
                MercadoPagoConnection.id.desc(),
            )
        ).all()
    )


def _requires_hold(
    settings: Settings, *, current: MercadoPagoConnection | None, new: MercadoPagoConnection
) -> bool:
    if current is None or new.connection_mode == "local_sandbox":
        return False
    if current.mp_user_id and current.mp_user_id == new.mp_user_id:
        return False
    # Fora de producao, alternar entre contas de teste nao move dinheiro de verdade
    return settings.app_env == "production" or (
        current.connection_mode in _PRODUCTION_MODES and new.connection_mode in _PRODUCTION_MODES
    )


def _activate(db: Session, conn: MercadoPagoConnection) -> None:
    # O token anterior fica guardado para confirmar pedidos abertos na conta antiga
    db.execute(
        update(MercadoPagoConnection)
        .where(MercadoPagoConnection.is_active.is_(True))
        .values(is_active=False)
    )
    conn.is_active = True


def _snapshot(conn: MercadoPagoConnection | None) -> dict[str, Any] | None:
    if conn is None:
        return None
    return {
        "connection_id": conn.id,
        "mode": conn.connection_mode,
        "mp_user_id": conn.mp_user_id,
        "collector_email": conn.collector_email,
    }


def _erase_tokens(conn: MercadoPagoConnection | None) -> None:
    if conn is not None:
        conn.access_token_enc = ""
        conn.refresh_token_enc = None
        conn.webhook_secret_enc = None


def install_connection(
    db: Session,
    settings: Settings,
    conn: MercadoPagoConnection,
    *,
    admin_user: User,
    action: str,
    after_data: dict[str, Any],
    audit_ctx: dict[str, str | None] | None = None,
) -> MercadoPagoAccountChange | None:
    """Liga a conta que recebe o dinheiro.

    Se for a mesma conta, vale na hora. Se a conta mudar, comeca uma espera de 24 horas e o dono
    e avisado por e-mail: quem invadir o painel nao desvia o dinheiro sem ninguem ver.
    """
    known = list_known_connections(db)
    current = known[0] if known else None
    before = _snapshot(get_active_mp_connection(db) or current)

    if not _requires_hold(settings, current=current, new=conn):
        db.add(conn)
        _activate(db, conn)
        db.flush()
        record_audit_log(
            db,
            action=action,
            entity_type="mercadopago_connection",
            entity_id=conn.id,
            actor_user=admin_user,
            before_data=before,
            after_data=after_data,
            **(audit_ctx or {}),
        )
        db.commit()
        if settings.app_env == "production":
            notify_owner(
                db,
                settings,
                subject="Conta do Mercado Pago conectada",
                body=(
                    f"A loja recebe pagamentos na conta {account_label(conn)}.\n"
                    f"Conectada por: {admin_user.email}\n\n"
                    "Se você não reconhece essa ação, entre no Admin, desconecte a conta e troque a senha."
                ),
            )
        return None

    assert current is not None
    if settings.app_env == "production" and not settings.is_owner_email_configured:
        raise DomainValidationError(
            "Trocar a conta recebedora exige avisar o dono da loja por e-mail. "
            "Configure PAYMENT_OWNER_EMAIL e SMTP_* no servidor e tente de novo.",
            details={"code": "OWNER_ALERT_NOT_CONFIGURED"},
        )

    now = utc_now()
    pending = get_pending_change(db)
    if pending is not None:
        _resolve_change(db, pending, status="superseded", resolution="nova solicitacao")
    conn.is_active = False
    db.add(conn)
    db.flush()
    change = MercadoPagoAccountChange(
        status="pending",
        previous_mp_user_id=current.mp_user_id,
        previous_label=account_label(current),
        new_connection_id=conn.id,
        requested_by_user_id=admin_user.id,
        requester_auth_version=compute_auth_version(admin_user),
        requested_ip=(audit_ctx or {}).get("ip_address"),
        effective_at=now + ACCOUNT_CHANGE_HOLD,
    )
    db.add(change)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise DomainValidationError(
            "Outra troca de conta foi solicitada ao mesmo tempo. Atualize a página."
        ) from exc
    record_audit_log(
        db,
        action="mercadopago.account_change_requested",
        entity_type="mercadopago_account_change",
        entity_id=change.id,
        actor_user=admin_user,
        before_data=before,
        after_data={**after_data, "effective_at": change.effective_at.isoformat()},
        **(audit_ctx or {}),
    )
    db.commit()
    send_owner_change_alert(db, settings, change)
    return change


# carencia


def get_pending_change(db: Session) -> MercadoPagoAccountChange | None:
    return db.scalar(
        select(MercadoPagoAccountChange).where(MercadoPagoAccountChange.status == "pending")
    )


def serialize_pending_change(db: Session, settings: Settings) -> dict[str, Any] | None:
    change = get_pending_change(db)
    if change is None:
        return None
    conn = db.get(MercadoPagoConnection, change.new_connection_id)
    return {
        "id": change.id,
        "new_account": account_label(conn) if conn is not None else "Conta Mercado Pago",
        "previous_account": change.previous_label,
        "effective_at": as_utc(change.effective_at).isoformat(),
        "waiting_owner_alert": change.owner_notified_at is None and _alert_is_mandatory(settings),
    }


def _alert_is_mandatory(settings: Settings) -> bool:
    return settings.app_env == "production" or settings.is_owner_email_configured


def _resolve_change(
    db: Session, change: MercadoPagoAccountChange, *, status: str, resolution: str
) -> bool:
    """Encerra a troca pendente. O UPDATE condicional decide entre cancelar e aplicar ao mesmo tempo."""
    claimed = db.execute(
        update(MercadoPagoAccountChange)
        .where(
            MercadoPagoAccountChange.id == change.id,
            MercadoPagoAccountChange.status == "pending",
        )
        .values(status=status, resolution=resolution[:120], resolved_at=utc_now())
    )
    if claimed.rowcount != 1:
        return False
    db.refresh(change)
    if status != "applied":
        _erase_tokens(db.get(MercadoPagoConnection, change.new_connection_id))
        db.flush()
    return True


def _public_base_url(settings: Settings) -> str:
    domain = (settings.app_domain or "").strip()
    if domain:
        return f"https://{domain}"
    return (settings.public_base_url or f"http://{settings.host}:{settings.port}").rstrip("/")


def build_cancel_url(settings: Settings, change: MercadoPagoAccountChange) -> str:
    """Link do dono: funciona sem login e serve apenas para cancelar esta troca."""
    token = create_challenge_token(
        user_id=change.id, purpose=_CANCEL_PURPOSE, settings=settings, ttl_seconds=7 * 86400
    )
    return f"{_public_base_url(settings)}/pagamentos/cancelar-troca?token={token}"


def send_owner_change_alert(
    db: Session, settings: Settings, change: MercadoPagoAccountChange
) -> bool:
    """Envia o alerta uma vez. As 24h contam a partir do envio, nao do pedido."""
    now = utc_now()
    claimed = db.execute(
        update(MercadoPagoAccountChange)
        .where(
            MercadoPagoAccountChange.id == change.id,
            MercadoPagoAccountChange.status == "pending",
            MercadoPagoAccountChange.owner_notified_at.is_(None),
            or_(
                MercadoPagoAccountChange.owner_alert_attempted_at.is_(None),
                MercadoPagoAccountChange.owner_alert_attempted_at < now - _OWNER_ALERT_RETRY,
            ),
        )
        .values(owner_alert_attempted_at=now),
        execution_options=_NO_SYNC,
    )
    db.commit()
    if claimed.rowcount != 1:
        return False
    db.refresh(change)
    conn = db.get(MercadoPagoConnection, change.new_connection_id)
    requester = db.get(User, change.requested_by_user_id) if change.requested_by_user_id else None
    sent = notify_owner(
        db,
        settings,
        subject="URGENTE: pedido para trocar a conta que recebe seus pagamentos",
        body=(
            f"Recebe hoje: {change.previous_label}\n"
            f"Vai receber: {account_label(conn) if conn else 'conta desconhecida'}\n"
            f"Pedido por: {requester.email if requester else 'usuário removido'}\n"
            f"IP: {change.requested_ip or 'desconhecido'}\n\n"
            "A troca acontece 24 horas depois deste aviso. Até lá nada muda.\n\n"
            "Depois de cancelar, troque a senha e o 2FA do Admin.\n\n"
            f"{CANCEL_ACCOUNT_LINE}{build_cancel_url(settings, change)}"
        ),
    )
    if sent:
        notified = utc_now()
        db.execute(
            update(MercadoPagoAccountChange)
            .where(
                MercadoPagoAccountChange.id == change.id,
                MercadoPagoAccountChange.status == "pending",
            )
            .values(owner_notified_at=notified, effective_at=notified + ACCOUNT_CHANGE_HOLD)
        )
        db.commit()
        db.refresh(change)
    return sent


def find_change_by_cancel_token(
    db: Session, settings: Settings, token: str
) -> MercadoPagoAccountChange | None:
    payload = verify_challenge_token(token, expected_purpose=_CANCEL_PURPOSE, settings=settings, db=db)
    return db.get(MercadoPagoAccountChange, int(payload["sub"])) if payload else None


def cancel_account_change(
    db: Session,
    settings: Settings,
    change: MercadoPagoAccountChange | None,
    *,
    admin_user: User | None = None,
    reason: str,
    audit_ctx: dict[str, str | None] | None = None,
) -> None:
    """Cancela a troca pendente. Basta ser admin ou ter o link do dono, pois cancelar nao desvia nada."""
    if change is None or not _resolve_change(db, change, status="cancelled", resolution=reason):
        db.rollback()
        raise ResourceNotFoundError("Não há troca de conta pendente para cancelar.")
    record_audit_log(
        db,
        action="mercadopago.account_change_cancelled",
        entity_type="mercadopago_account_change",
        entity_id=change.id,
        actor_user=admin_user,
        actor_channel="web_admin" if admin_user is not None else "system",
        after_data={"reason": reason},
        **(audit_ctx or {}),
    )
    db.commit()
    notify_owner(
        db,
        settings,
        subject="Troca da conta de pagamentos cancelada",
        body=(
            f"A loja continua com a conta {change.previous_label}.\nMotivo: {reason}\n\n"
            "Se você não pediu essa troca, mude a senha e o 2FA do Admin."
        ),
    )


def apply_due_account_change(db: Session, settings: Settings) -> bool:
    """Conclui a troca cuja carencia terminou, se o dono foi avisado e quem pediu continua valido."""
    change = get_pending_change(db)
    if change is None:
        return False
    if change.owner_notified_at is None and _alert_is_mandatory(settings):
        send_owner_change_alert(db, settings, change)
        return False
    if as_utc(change.effective_at) > utc_now():
        return False

    requester = db.get(User, change.requested_by_user_id) if change.requested_by_user_id else None
    if (
        requester is None
        or not requester.is_active
        or not is_admin_role(requester.role)
        or not hmac.compare_digest(compute_auth_version(requester), change.requester_auth_version)
    ):
        cancel_account_change(
            db,
            settings,
            change,
            reason="o acesso de quem pediu mudou durante a carência",
        )
        return False

    conn = db.get(MercadoPagoConnection, change.new_connection_id)
    if conn is None or not decrypt_secret(conn.access_token_enc, settings):
        cancel_account_change(db, settings, change, reason="a credencial nova não está mais disponível")
        return False

    before = _snapshot(get_active_mp_connection(db))
    if not _resolve_change(db, change, status="applied", resolution="carencia concluida"):
        db.rollback()
        return False
    _activate(db, conn)
    record_audit_log(
        db,
        action="mercadopago.account_change_applied",
        entity_type="mercadopago_account_change",
        entity_id=change.id,
        actor_user=requester,
        actor_channel="system",
        before_data=before,
        after_data=_snapshot(conn),
    )
    db.commit()
    notify_owner(
        db,
        settings,
        subject="A conta que recebe seus pagamentos mudou",
        body=(
            f"Antes: {change.previous_label}\nAgora: {account_label(conn)}\n\n"
            "Se você não reconhece essa troca, entre no Admin e desconecte a conta imediatamente."
        ),
    )
    return True
