"""Avisos do pedido gravados na mesma transacao que a mudanca: pedido novo, pago, etapa e estorno.

Se o servidor cair entre a mudanca e a mensagem, o aviso continua na tabela e o processo de fundo envia.
O aviso sai daqui no mesmo commit que grava as mensagens dele, ANTES de qualquer envio: por isso nada se repete.
Uma queda no instante do envio deixa a mensagem em "Mensagens que nao sairam", para o gestor conferir.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
import logging
from typing import Any

import httpx
from sqlalchemy import Row, delete, insert, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import utc_now
from app.database.models import (
    NotificationDispatchLog,
    Order,
    PaymentRefund,
    PaymentTransaction,
    PendingOrderNotice,
    User,
)
from app.services.courier_delivery import active_couriers, needs_courier
from app.services.notice_pace import is_paced
from app.services.order_messages import (
    COURIER_COMES_LATER,
    build_new_order_staff_message,
    build_order_brief,
    build_paid_order_staff_message,
    buyer_contact,
    customer_is_told,
    money,
    notify_order_customer,
)
from app.services.owner_alerts import notify_owner
from app.services.staff_notifications import IN_DOUBT, dispatch_staff_notification, send_recorded, settle
from app.services.staff_order_link import personal_links
from app.services.whatsapp_cloud_service import build_whatsapp_sender

logger = logging.getLogger(__name__)

PAID_STAFF = "paid_staff"
# Confirmacao da compra: vale para o pedido pago e para o que sera pago depois
PAID_CUSTOMER = "paid_customer"
PAYMENT_REVIEW = "payment_review"
NEW_ORDER_STAFF = "new_order_staff"
REFUND_OWNER = "refund_owner"
REFUNDED = "refunded"
# Mudanca de etapa feita no painel: o proprio nome da mensagem ao cliente
_STEP_MESSAGES = frozenset({"ready", "shipped", "delivered", "cancelled"})
_TO_CUSTOMER = _STEP_MESSAGES | {PAID_CUSTOMER, REFUNDED}

# Quem gravou envia logo em seguida. O prazo so evita trabalho em dobro: quem impede a repeticao e `_leave_queue`
_FIRST_WAIT = timedelta(minutes=1)
# Falhou com certeza e nada saiu: 15 s, 1 min, 4 min e 10 min
_RETRY_WAITS = tuple(timedelta(seconds=seconds) for seconds in (15, 60, 240, 600))
_MAX_ATTEMPTS = len(_RETRY_WAITS) + 1
_BATCH = 50


def _add(db: Session, order: Order, kind: str, **values: str | int | None) -> PendingOrderNotice:
    notice = PendingOrderNotice(order_id=order.id, kind=kind, attempts=0, next_try_at=utc_now() + _FIRST_WAIT, **values)
    db.add(notice)
    return notice


def queue_paid_order(db: Session, order: Order) -> list[PendingOrderNotice]:
    """Pedido pago: loja e cliente. O entregador e avisado depois, na preparacao. Nao faz commit."""
    return [_add(db, order, kind) for kind in (PAID_STAFF, PAID_CUSTOMER)]


def queue_payment_review(db: Session, order: Order, *, payment_id: str | None, reason: str) -> PendingOrderNotice:
    """Dinheiro recebido que exige decisao humana (estorno ou atendimento). Nao faz commit."""
    return _add(db, order, PAYMENT_REVIEW, payment_id=payment_id, reason=reason)


def queue_new_order(db: Session, order: Order) -> list[PendingOrderNotice]:
    """Pedido que sera pago na loja ou na entrega. Nao faz commit: vale junto com o pedido."""
    return [_add(db, order, kind) for kind in (NEW_ORDER_STAFF, PAID_CUSTOMER)]


def queue_order_step(db: Session, order: Order, message: str) -> PendingOrderNotice:
    """Etapa mudada no painel, para o cliente. Nao faz commit."""
    return _add(db, order, message)


def queue_refund(db: Session, order: Order, refund: PaymentRefund) -> list[PendingOrderNotice]:
    """Dinheiro devolvido: dono da loja e cliente. Nao faz commit: vale junto com o estorno."""
    return [_add(db, order, kind, refund_id=refund.id) for kind in (REFUND_OWNER, REFUNDED)]


def _still_makes_sense(order: Order, kind: str) -> bool:
    """O aviso atrasado nao pode mandar separar um pedido que ja foi estornado, cancelado ou entregue."""
    if kind in {PAYMENT_REVIEW, REFUND_OWNER, REFUNDED}:
        return True
    if kind == "ready":
        return order.ready_for_pickup_at is not None and order.status == "preparing"
    if kind in _STEP_MESSAGES:
        return order.status == kind
    if order.payment_status in {"pending", "failed", "refunded"} or order.status == "cancelled":
        return False
    return kind == PAID_CUSTOMER or order.status != "delivered"


def _send(
    db: Session,
    settings: Settings,
    notice: PendingOrderNotice,
    order: Order,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any] | None:
    """Grava as mensagens, tira o aviso da fila e so entao envia. None = outro processo ja cuidou."""
    if notice.kind == REFUND_OWNER:
        return _tell_owner(db, settings, notice, order, wuzapi_transport)
    result = _record(db, settings, notice, order, wuzapi_transport)
    if not _leave_queue(db, notice):
        return None
    client, cfg = build_whatsapp_sender(db, settings, transport=wuzapi_transport)
    send_recorded(db, settings, result, client=client, cfg=cfg)
    return result


def _leave_queue(db: Session, notice: PendingOrderNotice) -> bool:
    """Tira da fila junto com o que ja foi gravado. Se outro processo tirou antes, nada disto vale."""
    left = db.execute(
        delete(PendingOrderNotice)
        .where(PendingOrderNotice.id == notice.id, PendingOrderNotice.attempts == notice.attempts)
        .execution_options(synchronize_session=False)
    )
    if left.rowcount != 1:
        db.rollback()
        return False
    db.commit()
    return True


def _tell_owner(
    db: Session,
    settings: Settings,
    notice: PendingOrderNotice,
    order: Order,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any] | None:
    refund = db.get(PaymentRefund, notice.refund_id) if notice.refund_id else None
    assert refund is not None
    actor = db.get(User, refund.requested_by_user_id) if refund.requested_by_user_id else None
    subject = f"Estorno de {money(refund.amount)} no pedido {order.order_number}"
    # A marca so some quando o alerta sai
    doubt = NotificationDispatchLog(
        event_type=notice.kind,
        department="dono",
        reference_code=order.order_number,
        recipient_name="Dono da loja",
        message=subject,
        provider="local_audit",
        status="failed",
        error_message=IN_DOUBT,
    )
    db.add(doubt)
    db.flush()
    if not _leave_queue(db, notice):
        return None
    attempts = notice.attempts + 1
    sent = notify_owner(
        db,
        # A copia por WhatsApp sai so na primeira vez: repetir por causa do e-mail duplicaria a mensagem
        settings if attempts == 1 else settings.model_copy(update={"payment_owner_whatsapp": None}),
        subject=subject,
        body=(
            f"Pedido: {order.order_number}\nValor devolvido: {money(refund.amount)}\n"
            f"Feito por: {f'{actor.full_name} ({actor.email})' if actor else 'conta removida'}\n"
            f"Motivo: {refund.reason}\n\n"
            "Se você não reconhece este estorno, troque as senhas do painel agora."
        ),
        wuzapi_transport=wuzapi_transport,
    )
    mark = NotificationDispatchLog.id == doubt.id
    if sent:
        settle(db, delete(NotificationDispatchLog).where(mark))
    elif settings.is_owner_email_configured and attempts < _MAX_ATTEMPTS:
        again = insert(PendingOrderNotice).values(
            order_id=order.id,
            kind=notice.kind,
            refund_id=refund.id,
            attempts=attempts,
            next_try_at=utc_now() + _RETRY_WAITS[attempts - 1],
        )
        settle(db, delete(NotificationDispatchLog).where(mark), again)
    else:
        why = "O e-mail do alerta ao dono falhou." if settings.is_owner_email_configured else "Falta configurar o e-mail do dono."
        settle(db, update(NotificationDispatchLog).where(mark).values(error_message=why))
    return {"status": "sent" if sent else "failed"}


def _record(
    db: Session,
    settings: Settings,
    notice: PendingOrderNotice,
    order: Order,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """Monta e grava as mensagens, sem commit e sem enviar."""
    if notice.kind in _TO_CUSTOMER:
        refund = db.get(PaymentRefund, notice.refund_id) if notice.refund_id else None
        kind = notice.kind
        if kind == PAID_CUSTOMER:
            kind = "paid" if order.payment_status == "paid" else "received"
        return notify_order_customer(
            db,
            settings,
            order=order,
            kind=kind,
            amount=refund.amount if refund else None,
            wuzapi_transport=wuzapi_transport,
            commit=False,
        )
    personal = personal_links(db, settings, order) if notice.kind in {PAID_STAFF, NEW_ORDER_STAFF} else None
    if notice.kind == NEW_ORDER_STAFF:
        message = build_new_order_staff_message(order)
    elif notice.kind == PAID_STAFF:
        environment = db.scalar(select(PaymentTransaction.environment).where(PaymentTransaction.order_id == order.id))
        message = build_paid_order_staff_message(db, order, is_test=environment == "sandbox")
    else:
        message = (
            "ATENCAO: PAGAMENTO PRECISA DE REVISAO\n"
            f"Pedido: {order.order_number}\n"
            f"Pagamento Mercado Pago: {notice.payment_id or '-'}\n"
            f"Motivo: {notice.reason}\n"
            "Nenhum estorno foi feito automaticamente. Verifique no painel do Mercado Pago."
        )
    if personal is not None and needs_courier(order) and active_couriers(db):
        message += COURIER_COMES_LATER
    return dispatch_staff_notification(
        department="vendas",
        event_type="sales_reservation",
        message=message,
        reference_code=order.order_number,
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
        commit=False,
        personal=personal,
        brief=build_order_brief(db, order) if personal is not None else None,
    )


def _retry_later(db: Session, notice_id: int, seen_attempts: int) -> None:
    """Falhou antes de sair: marca a proxima tentativa ou, na ultima, mostra em "Mensagens que nao sairam"."""
    waiting = (PendingOrderNotice.id == notice_id, PendingOrderNotice.attempts == seen_attempts)
    try:
        if seen_attempts + 1 < _MAX_ATTEMPTS:
            db.execute(
                update(PendingOrderNotice)
                .where(*waiting)
                .values(attempts=seen_attempts + 1, next_try_at=utc_now() + _RETRY_WAITS[seen_attempts])
                .execution_options(synchronize_session=False)
            )
            db.commit()
            return
        notice = db.scalar(select(PendingOrderNotice).where(*waiting))
        if notice is None:
            return
        order = db.get(Order, notice.order_id)
        db.add(
            NotificationDispatchLog(
                event_type=notice.kind,
                department="cliente" if notice.kind in _TO_CUSTOMER else "vendas",
                reference_code=order.order_number if order else None,
                recipient_name="Aviso não enviado",
                message=notice.reason or "Confira o pedido no painel e avise quem precisa.",
                provider="local_audit",
                status="failed",
                error_message="O aviso não pôde ser montado.",
            )
        )
        _leave_queue(db, notice)
    except SQLAlchemyError:
        # Banco ocupado: o aviso segue na fila com o prazo que ja tinha
        db.rollback()


def _waits_in_line(db: Session, settings: Settings, notice: PendingOrderNotice) -> bool:
    """O aviso espera a vez? Nao espera o que nao vira mensagem agora, nem o e-mail do estorno ao dono."""
    if notice.kind == REFUND_OWNER:
        return False
    if notice.kind in _TO_CUSTOMER:
        order = db.get(Order, notice.order_id)
        told = "paid" if notice.kind == PAID_CUSTOMER else notice.kind
        if order is None or not customer_is_told(db, told) or buyer_contact(db, order)[1] is None:
            return False
    client, _cfg = build_whatsapp_sender(db, settings)
    return client is not None


def deliver_notices(
    db: Session,
    settings: Settings,
    notices: Sequence[PendingOrderNotice],
    *,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> dict[str, dict[str, Any]]:
    """Envia o que acabou de ser gravado ou, com o intervalo ligado, deixa na fila com o resultado `queued`."""
    if not is_paced(settings):
        return _deliver_now(db, settings, notices, wuzapi_transport=wuzapi_transport)
    try:
        waiting = [notice.kind for notice in notices if _waits_in_line(db, settings, notice)]
        db.commit()
    except SQLAlchemyError:
        # Banco ocupado: todos seguem gravados, e o processo de fundo envia
        db.rollback()
        return {}
    now = [notice for notice in notices if notice.kind not in waiting]
    results: dict[str, dict[str, Any]] = {kind: {"status": "queued", "error": None, "deliveries": []} for kind in waiting}
    return results | _deliver_now(db, settings, now, wuzapi_transport=wuzapi_transport)


def turn_next_into_messages(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> bool:
    """Transforma o proximo aviso de pedido em mensagens na fila. Falso quando nao ha nenhum."""
    notice = db.execute(
        select(PendingOrderNotice.id, PendingOrderNotice.kind, PendingOrderNotice.attempts)
        # Ninguem envia na hora com o intervalo ligado, entao a primeira tentativa nao tem prazo
        .where(or_(PendingOrderNotice.attempts == 0, PendingOrderNotice.next_try_at <= utc_now()))
        .order_by(PendingOrderNotice.id)
        .limit(1)
    ).first()
    if notice is None:
        return False
    _deliver_now(db, settings, [notice], wuzapi_transport=wuzapi_transport)
    return True


def _deliver_now(
    db: Session,
    settings: Settings,
    notices: Sequence[PendingOrderNotice | Row[tuple[int, str, int]]],
    *,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> dict[str, dict[str, Any]]:
    """Envia o que ja esta gravado. Uma falha fica para o processo de fundo e nunca desfaz a mudanca do pedido."""
    results: dict[str, dict[str, Any]] = {}
    # Lido antes de comecar: uma falha no meio descarta o que a sessao tem em memoria
    for notice_id, kind, attempts in [(notice.id, notice.kind, notice.attempts) for notice in notices]:
        try:
            notice = db.get(PendingOrderNotice, notice_id, populate_existing=True)
            if notice is None or notice.attempts != attempts:
                continue
            order = db.get(Order, notice.order_id, populate_existing=True)
            if order is None or not _still_makes_sense(order, kind):
                _leave_queue(db, notice)
            elif (result := _send(db, settings, notice, order, wuzapi_transport)) is not None:
                results[kind] = result
        except Exception as exc:
            db.rollback()
            logger.error("Aviso de pedido nao enviado (%s)", type(exc).__name__)
            _retry_later(db, notice_id, attempts)
    return results


def send_overdue_notices(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> int:
    """Envia os avisos que ficaram para tras porque o processo caiu ou o envio deu erro."""
    if is_paced(settings):
        return 0
    overdue = db.execute(
        select(PendingOrderNotice.id, PendingOrderNotice.kind, PendingOrderNotice.attempts)
        .where(PendingOrderNotice.next_try_at <= utc_now())
        .order_by(PendingOrderNotice.id)
        .limit(_BATCH)
    ).all()
    # Cada um separado: o resultado e guardado por tipo, e pedidos diferentes repetem o tipo
    return sum(
        len(_deliver_now(db, settings, [notice], wuzapi_transport=wuzapi_transport)) for notice in overdue
    )
