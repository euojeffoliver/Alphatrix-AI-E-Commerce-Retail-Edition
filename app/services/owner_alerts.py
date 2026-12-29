"""Alertas ao dono da loja sobre a conta que recebe os pagamentos.

O destino vem do ambiente do servidor: quem invade o Admin nao consegue troca-lo nem silencia-lo.
"""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import NotificationDispatchLog
from app.exceptions import AlphatrixBaseError

logger = logging.getLogger(__name__)

_OWNER_NAME = "Dono da loja"

_SMTP_TIMEOUT_SECONDS = 10


def _send_email(settings: Settings, *, to: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.smtp_from or settings.smtp_username
    message["To"] = to
    message.set_content(body)

    context = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        client: smtplib.SMTP = smtplib.SMTP_SSL(
            settings.smtp_host, settings.smtp_port, timeout=_SMTP_TIMEOUT_SECONDS, context=context
        )
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=_SMTP_TIMEOUT_SECONDS)
    with client:
        if settings.smtp_security == "starttls":
            client.starttls(context=context)
        if settings.smtp_username and settings.smtp_password is not None:
            client.login(settings.smtp_username, settings.smtp_password.get_secret_value())
        client.send_message(message)


def send_account_email(settings: Settings, *, to: str, subject: str, body: str) -> bool:
    """Aviso ao dono de uma conta da loja; sem SMTP configurado, nao faz nada."""
    if not settings.smtp_host or not (settings.smtp_from or settings.smtp_username):
        return False
    try:
        _send_email(settings, to=to, subject=subject, body=body)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        logger.warning("E-mail de aviso da conta falhou (%s)", type(exc).__name__)
        return False
    return True


def notify_owner(
    db: Session,
    settings: Settings,
    *,
    subject: str,
    body: str,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> bool:
    """Avisa o dono e devolve se o e-mail saiu; o WhatsApp e so uma copia, pois o Admin o configura.

    Faz commit: chame depois de gravar a mudanca.
    """
    if settings.payment_owner_whatsapp:
        # Import tardio: o canal depende de modulos que usam o medidor de IA, que chama este alerta
        from app.services.notice_pace import is_paced
        from app.services.staff_notifications import addressed_to, send_message, with_company_header
        from app.services.whatsapp_cloud_service import build_whatsapp_sender

        try:
            client, _cfg = build_whatsapp_sender(db, settings, transport=wuzapi_transport)
            message = with_company_header(db, f"{subject}\n\n{body}", settings=settings)
            message = addressed_to(message, _OWNER_NAME)
            if client is not None and is_paced(settings):
                db.add(
                    NotificationDispatchLog(
                        event_type="owner_alert",
                        department="dono",
                        recipient_name=_OWNER_NAME,
                        recipient_phone=settings.payment_owner_whatsapp[:160],
                        message=message,
                        provider=getattr(client, "provider", "wuzapi"),
                        status="pending_retry",
                    )
                )
                db.commit()
            elif client is not None:
                send_message(client, settings.payment_owner_whatsapp, message)
        except (AlphatrixBaseError, httpx.HTTPError, OSError, ValueError, SQLAlchemyError) as exc:
            if isinstance(exc, SQLAlchemyError):
                db.rollback()
            logger.warning("Copia do alerta ao dono por WhatsApp falhou (%s)", type(exc).__name__)

    if not settings.is_owner_email_configured:
        logger.warning("Alerta ao dono sem e-mail: configure PAYMENT_OWNER_EMAIL e SMTP_*.")
        return False
    try:
        _send_email(settings, to=settings.payment_owner_email or "", subject=subject, body=body)
    except (OSError, smtplib.SMTPException, ValueError) as exc:
        logger.error("E-mail de alerta ao dono falhou (%s)", type(exc).__name__)
        return False
    return True
