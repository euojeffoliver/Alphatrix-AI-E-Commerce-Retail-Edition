"""Quem leva cada entrega. A loja escolhe ao marcar "Em preparacao", e so o escolhido e avisado, com o proprio link.

Ele vem a caminho enquanto o pedido e separado e recebe outro aviso quando fica pronto. A loja pode trocar ate a
saida, e o entregador pode dizer que nao vai: ele sai da lista so naquele pedido.
Repetir a mesma acao nao envia nada de novo: o pedido guarda quem ja foi avisado.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import NotificationDispatchLog, NotificationRecipient, Order, OrderCourier, User
from app.exceptions import DomainValidationError
from app.services.notice_pace import WAITING_OPENING
from app.services.order_messages import build_courier_message, build_courier_update, is_pickup_order
from app.services.public_address_service import public_base_url
from app.services.staff_notifications import (
    COURIER,
    COURIER_CANCELLED,
    COURIER_LINE,
    COURIER_READY,
    COURIER_RELEASED,
    dispatch_staff_notification,
    send_recorded,
)
from app.services.staff_order_link import describe, person_token, personal_links, token_owner
from app.services.whatsapp_cloud_service import build_whatsapp_sender

CHANNEL = "courier_link"
LINK_TTL = timedelta(days=30)
READY = "ready_for_courier"
# Etapas que so existem com alguem para levar
STEPS_WITH_COURIER = frozenset({"preparing", READY, "shipped"})
_NOT_NEEDED = "Não precisou sair: a entrega mudou antes do envio."


def active_couriers(db: Session) -> Sequence[NotificationRecipient]:
    return db.scalars(
        select(NotificationRecipient)
        .where(NotificationRecipient.event_type == COURIER, NotificationRecipient.is_active.is_(True))
        .order_by(NotificationRecipient.recipient_name, NotificationRecipient.id)
    ).all()


def holder(db: Session, order: Order) -> NotificationRecipient | None:
    """Quem esta com a entrega e continua ativo. Pausado ou removido, a loja escolhe de novo."""
    return db.scalar(
        select(NotificationRecipient)
        .join(OrderCourier, OrderCourier.recipient_id == NotificationRecipient.id)
        .where(OrderCourier.order_id == order.id, NotificationRecipient.is_active.is_(True))
    )


def _declined(db: Session, order: Order) -> list[int]:
    row = db.get(OrderCourier, order.id, populate_existing=True)
    return list(row.declined_json) if row else []


def _available(db: Session, order: Order) -> tuple[list[NotificationRecipient], bool]:
    """Quem pode levar este pedido e se todos ja disseram que nao podem. Nesse caso a loja escolhe de novo."""
    people, declined = list(active_couriers(db)), _declined(db, order)
    free = [person for person in people if person.id not in declined]
    return (free, False) if free or not people else (people, True)


def needs_courier(order: Order) -> bool:
    """Entrega em aberto, ja paga ou combinada, que alguem ainda precisa levar."""
    return (
        order.status in {"confirmed", "preparing", "shipped"}
        and order.payment_status not in {"pending", "failed", "refunded"}
        and not is_pickup_order(order)
    )


def link_owner(db: Session, settings: Settings, order_number: str, token: str) -> NotificationRecipient | None:
    return token_owner(db, settings, token, f"delivery:{order_number}", COURIER)


def personal_link(db: Session, settings: Settings, order: Order, person: NotificationRecipient) -> dict[str, str]:
    """Final da mensagem do entregador. Vazio sem endereco publico."""
    base_url = public_base_url(db, settings)
    if not base_url:
        return {}
    token = person_token(settings, person, f"delivery:{order.order_number}", LINK_TTL)
    return {
        person.whatsapp_phone: (
            f"\n\n{COURIER_LINE}{base_url}/entrega/{order.order_number}/{token}"
        )
    }


def pick_courier(db: Session, order: Order, courier_id: int | None) -> NotificationRecipient | None:
    """Quem assume agora. None se alguem ja esta com a entrega ou se a loja nao tem entregador cadastrado."""
    if holder(db, order) is not None:
        return None
    people, everyone_declined = _available(db, order)
    if courier_id is not None:
        person = next((person for person in people if person.id == courier_id), None)
        if person is None:
            raise DomainValidationError("Este entregador não está disponível para este pedido. Escolha outro.")
        return person
    if len(people) == 1 and not everyone_declined:
        return people[0]
    if people:
        raise DomainValidationError("Escolha o entregador deste pedido.")
    return None


def assign(
    db: Session,
    settings: Settings,
    order: Order,
    person: NotificationRecipient,
    *,
    previous: NotificationRecipient | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    **who: Any,
) -> dict[str, Any]:
    """Passa a entrega para a pessoa e grava o aviso dela. Nao faz commit."""
    row = db.get(OrderCourier, order.id, populate_existing=True) or OrderCourier(order_id=order.id, declined_json=[])
    row.recipient_id, row.courier_name = person.id, person.recipient_name
    row.declined_json = [declined for declined in row.declined_json if declined != person.id]
    db.add(row)
    record_audit_log(
        db,
        action="order.courier_chosen",
        entity_type="order",
        entity_id=order.order_number,
        before_data={"courier": previous.recipient_name if previous else None},
        after_data={"courier": person.recipient_name},
        **who,
    )
    return _tell(
        db, settings, order, COURIER, build_courier_message(db, settings, order), person,
        personal=personal_link(db, settings, order, person), wuzapi_transport=wuzapi_transport,
    )


def _tell(
    db: Session,
    settings: Settings,
    order: Order,
    event_type: str,
    message: str,
    person: NotificationRecipient,
    **options: Any,
) -> dict[str, Any]:
    return dispatch_staff_notification(
        department="entregadores",
        event_type=event_type,
        message=message,
        reference_code=order.order_number,
        db=db,
        settings=settings,
        commit=False,
        only=person,
        **options,
    )


def record_ready(
    db: Session, settings: Settings, order: Order, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> dict[str, Any] | None:
    """Produto separado: chama quem esta com a entrega. Nao faz commit."""
    person = holder(db, order)
    if person is None:
        return None
    message = build_courier_update(
        order, "Pronto para buscar na loja", "Retirar na loja e entregar ao cliente. O link da entrega é o mesmo."
    )
    return _tell(db, settings, order, COURIER_READY, message, person, wuzapi_transport=wuzapi_transport)


def send_now(
    db: Session,
    settings: Settings,
    results: Sequence[dict[str, Any]],
    *,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> None:
    """Envia o que ja foi gravado com commit. Uma falha aqui nunca desfaz a mudanca do pedido."""
    client, cfg = build_whatsapp_sender(db, settings, transport=wuzapi_transport)
    for result in results:
        send_recorded(db, settings, result, client=client, cfg=cfg)


def _cancel_unsent(db: Session, order: Order, *, chosen: NotificationRecipient | None = None) -> set[str]:
    """Os avisos desta entrega que ainda nao sairam deixam de valer. Devolve os telefones que nem foram avisados."""
    log = NotificationDispatchLog
    outdated = log.event_type.in_([COURIER, COURIER_READY])
    if chosen is not None:
        # "Nao precisa ir" so perde o sentido para quem foi escolhido de novo
        outdated = or_(outdated, (log.event_type == COURIER_RELEASED) & (log.recipient_phone == chosen.whatsapp_phone))
    rows = db.scalars(
        select(log).where(
            log.reference_code == order.order_number,
            outdated,
            or_(log.status == "pending_retry", (log.status == "logged_only") & (log.provider == "local_audit")),
        )
    ).all()
    untold: set[str] = set()
    for row in rows:
        # Se a fila pegou a mensagem neste instante, ela saiu
        cancelled = db.execute(
            update(log)
            .where(log.id == row.id, log.status == row.status)
            .values(status="logged_only", provider=WAITING_OPENING, error_message=_NOT_NEEDED)
            .execution_options(synchronize_session=False)
        )
        if cancelled.rowcount == 1 and row.event_type == COURIER:
            untold.add(row.recipient_phone or "")
    return untold


def can_change(db: Session, order: Order) -> bool:
    """Troca ate a saida. Depois dela, so se quem levava foi pausado ou removido."""
    if not needs_courier(order) or order.status == "confirmed":
        return False
    return order.status != "shipped" or holder(db, order) is None


def choose_courier(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    courier_id: int,
    replaces: int | None,
    actor: User | None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    **who: Any,
) -> dict[str, Any]:
    """Troca o entregador do pedido em preparacao. Quem estava antes e avisado de que nao precisa ir.

    `replaces` e quem a tela mostrava: duas pessoas escolhendo juntas nao trocam uma a outra sem ver.
    """
    db.refresh(order, with_for_update=True)
    before = holder(db, order)
    if before is not None and before.id == courier_id:
        db.commit()
        return {"changed": False, "courier_name": before.recipient_name, "notify_detail": "skipped"}
    if not can_change(db, order):
        raise DomainValidationError("O entregador só pode ser escolhido com o pedido em preparação.")
    if (before.id if before else None) != replaces:
        raise DomainValidationError("Outra pessoa acabou de mudar o entregador. Abra o pedido de novo.")
    people, _everyone_declined = _available(db, order)
    person = next((person for person in people if person.id == courier_id), None)
    if person is None:
        raise DomainValidationError("Este entregador não está disponível para este pedido. Escolha outro.")

    untold = _cancel_unsent(db, order, chosen=person)
    results = [
        assign(db, settings, order, person, previous=before, wuzapi_transport=wuzapi_transport, actor_user=actor, **who)
    ]
    if before is not None and before.whatsapp_phone not in untold:
        message = build_courier_update(
            order, "Entrega passada para outra pessoa", "Não precisa buscar nem entregar este pedido."
        )
        results.append(
            _tell(db, settings, order, COURIER_RELEASED, message, before, wuzapi_transport=wuzapi_transport)
        )
    db.commit()
    send_now(db, settings, results, wuzapi_transport=wuzapi_transport)
    return {
        "changed": True,
        "courier_name": person.recipient_name,
        "notify_detail": results[0]["deliveries"][0]["status"],
    }


def decline(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    person: NotificationRecipient,
    audit: dict[str, Any] | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> bool:
    """O entregador nao pode ir: sai da lista so neste pedido, e a loja e avisada para escolher outro."""
    db.refresh(order, with_for_update=True)
    current = holder(db, order)
    if current is None or current.id != person.id or not needs_courier(order) or order.status == "shipped":
        db.commit()
        return False
    row = db.get(OrderCourier, order.id, populate_existing=True)
    assert row is not None
    row.recipient_id, row.courier_name = None, None
    row.declined_json = [*row.declined_json, person.id]
    _cancel_unsent(db, order)
    record_audit_log(
        db,
        action="order.courier_declined",
        entity_type="order",
        entity_id=order.order_number,
        actor_channel=CHANNEL,
        actor_identifier=describe(person),
        after_data={"courier": person.recipient_name},
        **(audit or {}),
    )
    result = dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=build_courier_update(
            order, f"{person.recipient_name} não pode fazer a entrega", "Abra o pedido e escolha outro entregador."
        ),
        reference_code=order.order_number,
        db=db,
        settings=settings,
        commit=False,
        personal=personal_links(db, settings, order),
        wuzapi_transport=wuzapi_transport,
    )
    db.commit()
    send_now(db, settings, [result], wuzapi_transport=wuzapi_transport)
    return True


def tell_order_is_over(
    db: Session, settings: Settings, order: Order, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> None:
    """Pedido cancelado ou estornado antes da entrega: quem ja estava a caminho e avisado, uma vez so."""
    person = holder(db, order)
    over = order.status == "cancelled" or order.payment_status == "refunded"
    if person is None or not over or order.status == "delivered":
        return
    log = NotificationDispatchLog
    untold = _cancel_unsent(db, order)
    told_already = db.scalar(
        select(log.id)
        .where(
            log.event_type == COURIER_CANCELLED,
            log.reference_code == order.order_number,
            log.recipient_phone == person.whatsapp_phone,
        )
        .limit(1)
    )
    results = []
    if told_already is None and person.whatsapp_phone not in untold:
        message = build_courier_update(
            order, "Entrega cancelada", "Não entregue este pedido. Se já estiver com o produto, fale com a loja."
        )
        results = [_tell(db, settings, order, COURIER_CANCELLED, message, person, wuzapi_transport=wuzapi_transport)]
    db.commit()
    send_now(db, settings, results, wuzapi_transport=wuzapi_transport)


def courier_names(db: Session, orders: Sequence[Order]) -> dict[int, str]:
    """Entregador de cada pedido, para a lista do painel."""
    rows = db.execute(
        select(OrderCourier.order_id, OrderCourier.courier_name, NotificationRecipient.is_active)
        .outerjoin(NotificationRecipient, NotificationRecipient.id == OrderCourier.recipient_id)
        .where(OrderCourier.order_id.in_([order.id for order in orders]), OrderCourier.courier_name.is_not(None))
    )
    open_orders = {order.id for order in orders if needs_courier(order)}
    # Em entrega aberta, quem saiu da lista nao conta. No historico, o nome continua
    return {order_id: name for order_id, name, active in rows if active or order_id not in open_orders}


def describe_courier(db: Session, order: Order) -> dict[str, Any] | None:
    """O que a tela do pedido mostra. None quando o pedido e retirado na loja."""
    if is_pickup_order(order):
        return None
    person = holder(db, order)
    people, everyone_declined = _available(db, order)
    declined = _declined(db, order)
    return {
        "id": person.id if person else None,
        "name": courier_names(db, [order]).get(order.id),
        "can_change": can_change(db, order),
        # Antes da preparacao, a escolha vai junto com a mudanca de situacao
        "choose_with_step": needs_courier(order) and person is None,
        "everyone_declined": everyone_declined,
        "declined": [p.recipient_name for p in active_couriers(db) if p.id in declined],
        "options": [{"id": p.id, "name": p.recipient_name} for p in people],
    }
