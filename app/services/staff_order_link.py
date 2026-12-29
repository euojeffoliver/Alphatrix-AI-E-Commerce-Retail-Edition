"""Link da equipe: individual e com codigo no WhatsApp. O do pedido, para vendas, fica aqui; o do atendimento
humano usa as mesmas regras (`handoff_desk.py`).

O link sozinho nao abre nada: quem o recebe encaminhado nao tem o codigo, que vai para o numero cadastrado.
Pausar, remover ou trocar o numero da pessoa no painel derruba os links e os celulares liberados.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import NotificationRecipient, Order
from app.services import account_access
from app.services.public_address_service import public_base_url
from app.services.staff_notifications import STAFF_ORDER_LINE

EVENT_TYPE = "sales_reservation"
CHANNEL = "staff_link"
LINK_TTL = timedelta(days=7)
DEVICE_TTL = timedelta(days=7)
_PURPOSE = "staff_order"


def _sign(settings: Settings, recipient: NotificationRecipient, expires: int, scope: str) -> str:
    # O telefone entra na conta: outro numero no mesmo cadastro nao herda o acesso
    message = f"staff-v1:{scope}:{recipient.id}:{expires}:{recipient.whatsapp_phone}"
    key = settings.secret_key.get_secret_value().encode("utf-8")
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()


def person_token(settings: Settings, recipient: NotificationRecipient, scope: str, ttl: timedelta) -> str:
    expires = int((utc_now() + ttl).timestamp())
    return f"{recipient.id}-{expires}-{_sign(settings, recipient, expires, scope)}"


def token_owner(
    db: Session, settings: Settings, token: str, scope: str, event_type: str = EVENT_TYPE
) -> NotificationRecipient | None:
    """Pessoa dona do token, se ele e verdadeiro, esta no prazo e ela continua ativa no painel."""
    match = re.fullmatch(r"([0-9]{1,9})-([0-9]{1,12})-([0-9a-f]{64})", token)
    if match is None or int(match[2]) <= utc_now().timestamp():
        return None
    recipient = db.get(NotificationRecipient, int(match[1]))
    if recipient is None or not recipient.is_active or recipient.event_type != event_type:
        return None
    valid = hmac.compare_digest(match[3], _sign(settings, recipient, int(match[2]), scope))
    return recipient if valid else None


def link_token(settings: Settings, recipient: NotificationRecipient, order_number: str) -> str:
    return person_token(settings, recipient, f"order:{order_number}", LINK_TTL)


def link_owner(db: Session, settings: Settings, order_number: str, token: str) -> NotificationRecipient | None:
    return token_owner(db, settings, token, f"order:{order_number}")


def device_token(settings: Settings, recipient: NotificationRecipient) -> str:
    """Guardado no celular depois do codigo certo, para nao pedir outro a cada pedido."""
    return person_token(settings, recipient, "device", DEVICE_TTL)


def device_is_cleared(db: Session, settings: Settings, recipient: NotificationRecipient, token: str | None) -> bool:
    owner = token_owner(db, settings, token or "", "device", recipient.event_type)
    return owner is not None and owner.id == recipient.id


def personal_links(db: Session, settings: Settings, order: Order) -> dict[str, str]:
    """Final da mensagem de cada pessoa de vendas, por telefone. Vazio sem endereco publico."""
    base_url = public_base_url(db, settings)
    if not base_url:
        return {}
    people = db.scalars(
        select(NotificationRecipient).where(
            NotificationRecipient.event_type == EVENT_TYPE, NotificationRecipient.is_active.is_(True)
        )
    )
    return {
        person.whatsapp_phone: (
            f"\n\n{STAFF_ORDER_LINE}{base_url}/equipe/pedido/{order.order_number}"
            f"/{link_token(settings, person, order.order_number)}"
        )
        for person in people
    }


def describe(recipient: NotificationRecipient) -> str:
    """Quem agiu, como aparece no historico."""
    return f"{recipient.recipient_name} ({account_access.mask_phone(recipient.whatsapp_phone)})"


def send_access_code(
    db: Session,
    settings: Settings,
    recipient: NotificationRecipient,
    *,
    transport: httpx.BaseTransport | None = None,
) -> bool:
    """Manda o codigo ao numero cadastrado. Levanta CodeLimitError se pediu cedo ou vezes demais."""
    phone = recipient.whatsapp_phone
    code = account_access.issue_code(db, settings, owner=recipient, purpose=_PURPOSE, destination=phone)
    return account_access.send_code(db, settings, phone=phone, code=code, transport=transport, any_channel=True)


def confirm_access_code(
    db: Session,
    settings: Settings,
    recipient: NotificationRecipient,
    *,
    code: str,
    entity: tuple[str, str],
    audit: dict[str, Any],
) -> bool:
    row = account_access.check_code(db, settings, owner=recipient, purpose=_PURPOSE, code=code)
    # Um codigo enviado ao numero antigo nao vale depois da troca
    accepted = row is not None and row.destination == recipient.whatsapp_phone
    record_audit_log(
        db,
        action="staff_link.opened" if accepted else "staff_link.code_failed",
        entity_type=entity[0],
        entity_id=entity[1],
        actor_channel=CHANNEL,
        actor_identifier=describe(recipient),
        **audit,
    )
    db.commit()
    return accepted
