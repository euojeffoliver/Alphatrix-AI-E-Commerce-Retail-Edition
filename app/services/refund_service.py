"""Estorno pelo Mercado Pago iniciado no painel, com rastro antes da chamada e sem devolucao dupla.

Um estorno interrompido nunca e repetido as cegas: primeiro a loja consulta no Mercado Pago o que ja voltou.
So repete, com a mesma chave, o que ele diz nao ter feito, e so enquanto a chave e recente.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import secrets
from typing import Any

import httpx
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import as_utc, utc_now
from app.database.models import MercadoPagoConnection, Order, PaymentRefund, PaymentTransaction, PendingOrderNotice, User
from app.exceptions import AlphatrixBaseError, DomainValidationError, ExternalServiceError
from app.services import mercadopago_connection, mercadopago_service as mp
from app.services.mercadopago_account import list_known_connections
from app.services.order_messages import money
from app.services.courier_delivery import tell_order_is_over
from app.services.order_notice_queue import deliver_notices, queue_refund

logger = logging.getLogger(__name__)

_CENT = Decimal("0.01")
# Maior que a espera de uma chamada em andamento; e tambem o intervalo entre as tentativas do processo de fundo
_STUCK_AFTER = timedelta(minutes=3)
# A documentacao nao diz por quanto tempo a chave vale: depois disto repetir poderia virar outro estorno
_SAFE_TO_REPEAT = timedelta(hours=24)
# Passado o prazo so resta consultar, e o Mercado Pago pode confirmar dias depois
_OLD_CHECK_EVERY = timedelta(hours=1)
_BATCH = 20
_RETURNED = frozenset({"approved", "authorized"})
_NOT_RETURNED = frozenset({"rejected", "cancelled"})


def refunded_total(db: Session, order_id: int) -> Decimal:
    """Quanto deste pedido ja voltou ao cliente por estornos feitos aqui."""
    total = db.scalar(
        select(func.coalesce(func.sum(PaymentRefund.amount), 0)).where(
            PaymentRefund.order_id == order_id, PaymentRefund.status == "approved"
        )
    )
    return Decimal(total or 0).quantize(_CENT)


def _processing_refund(db: Session, order_id: int) -> PaymentRefund | None:
    return db.scalar(
        select(PaymentRefund).where(
            PaymentRefund.order_id == order_id, PaymentRefund.status == "processing"
        )
    )


_ALREADY_FINISHED = "Este estorno já terminou. Atualize a página para ver o resultado."


def _connection_for(db: Session, settings: Settings, tx: PaymentTransaction) -> MercadoPagoConnection | None:
    seller = _seller(tx)
    known = mercadopago_connection.payment_connections(db, settings, seller_hint=seller)
    return next((c for c in known if seller is None or c.mp_user_id == seller), None)


def _seller(tx: PaymentTransaction) -> str | None:
    return str((tx.raw_metadata_json or {}).get("mp_user_id") or "") or None


def _can_be_closed(db: Session, refund: PaymentRefund, tx: PaymentTransaction | None) -> bool:
    """O sistema nao resolve mais sozinho: a conta que recebeu saiu da loja ou o prazo para repetir passou."""
    now, created = utc_now(), as_utc(refund.created_at)
    if tx is None or created > now - _STUCK_AFTER:
        return False
    return not _account_is_here(db, tx) or created < now - _SAFE_TO_REPEAT


def _account_is_here(db: Session, tx: PaymentTransaction) -> bool:
    """A conta que recebeu este pagamento ainda esta ligada na loja?"""
    seller = _seller(tx)
    return any(
        c.access_token_enc and (seller is None or c.mp_user_id == seller) for c in list_known_connections(db)
    )


def refund_summary(db: Session, order: Order) -> dict[str, Any]:
    """O que ainda pode ser devolvido e o historico, para a tela do pedido."""
    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    paid_online = (
        tx is not None
        and tx.status == "approved"
        and bool(tx.provider_payment_id)
        and order.payment_status == "paid"
    )
    returned = refunded_total(db, order.id)
    available = (
        max(Decimal("0"), Decimal(tx.amount) - returned).quantize(_CENT)
        if paid_online and tx is not None
        else Decimal("0.00")
    )
    rows = db.scalars(
        select(PaymentRefund)
        .where(PaymentRefund.order_id == order.id)
        .order_by(PaymentRefund.id.desc())
    ).all()
    pending = next((r for r in rows if r.status == "processing"), None)
    return {
        "can_refund": available > 0,
        "pending": (
            {"id": pending.id, "amount": float(pending.amount), "can_close": _can_be_closed(db, pending, tx)} if pending else None
        ),
        "available_amount": float(available),
        "refunded_amount": float(returned),
        "history": [
            {
                "id": r.id,
                "amount": float(r.amount),
                "status": r.status,
                "reason": r.reason,
                "error": r.error_detail,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


def validate_refund_request(
    db: Session, order: Order, amount: Decimal | None, *, repeat_id: int | None = None
) -> Decimal:
    """Confere o pedido e o valor antes de gastar o codigo 2FA. Devolve o valor a estornar."""
    if repeat_id is not None:
        asked_for = _processing_refund(db, order.id)
        if asked_for is None or asked_for.id != repeat_id:
            raise DomainValidationError(_ALREADY_FINISHED)
    summary = refund_summary(db, order)
    if not summary["can_refund"]:
        raise DomainValidationError(
            "Este pedido não tem valor pago pelo Mercado Pago para estornar."
        )
    available = Decimal(str(summary["available_amount"])).quantize(_CENT)
    pending = _processing_refund(db, order.id)
    if pending is not None:
        # Campo vazio quer dizer "tudo": tambem nao pode virar o valor do que esta pendente
        asked = available if amount is None else amount.quantize(_CENT)
        if asked != Decimal(pending.amount):
            raise DomainValidationError(
                f"Há um estorno de {money(pending.amount)} sem confirmação. "
                f"Enquanto ele não termina, só dá para repetir esse mesmo valor, e não {money(asked)}."
            )
        return asked
    value = available if amount is None else amount.quantize(_CENT)
    if value <= 0:
        raise DomainValidationError("Informe um valor maior que zero.")
    if value > available:
        raise DomainValidationError(f"O valor máximo para estornar é {money(available)}.")
    return value


def _open_refund(
    db: Session, *, order: Order, tx: PaymentTransaction, amount: Decimal, reason: str, actor: User
) -> PaymentRefund:
    refund = PaymentRefund(
        order_id=order.id,
        provider_payment_id=str(tx.provider_payment_id),
        idempotency_key=secrets.token_hex(24),
        amount=amount,
        reason=reason,
        status="processing",
        requested_by_user_id=actor.id,
    )
    db.add(refund)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise DomainValidationError(
            "Outro estorno deste pedido está em andamento. Atualize a página."
        ) from exc
    return refund


def _is_simulated(db: Session, tx: PaymentTransaction) -> bool:
    active = mp.get_active_mp_connection(db)
    # Trocar a loja para o modo simulado nao pode "devolver" um pagamento real
    paid_in = (tx.raw_metadata_json or {}).get("connection_mode")
    return paid_in in {None, "local_sandbox"} and active is not None and active.connection_mode == "local_sandbox"


def _request(
    db: Session,
    settings: Settings,
    *,
    refund: PaymentRefund,
    tx: PaymentTransaction,
    transport: httpx.BaseTransport | None,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    """Fala com os estornos do pagamento: com `body` pede um, sem ele so consulta."""
    connection = _connection_for(db, settings, tx)
    if connection is None:
        raise DomainValidationError(
            "A conta do Mercado Pago que recebeu este pagamento não está mais conectada. "
            "Faça o estorno direto no Mercado Pago."
        )
    token = mercadopago_connection.get_valid_access_token(db, settings, connection, transport=transport)
    url = f"{mercadopago_connection.MP_API_BASE}/v1/payments/{refund.provider_payment_id}/refunds"
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(timeout=20.0, transport=transport) as client:
        if body is None:
            return client.get(url, headers=headers)
        return client.post(url, headers=headers | {"X-Idempotency-Key": refund.idempotency_key}, json=body)


def _finished_id(db: Session, refund: PaymentRefund, data: Any) -> str:
    """Id do estorno que terminou. Ainda em analise, guarda o id: a consulta seguinte acha exatamente este."""
    if not isinstance(data, dict):
        raise ExternalServiceError("O Mercado Pago respondeu de um jeito que a loja não entende.")
    provider_id, status = str(data.get("id") or ""), str(data.get("status") or "approved")
    if status in _NOT_RETURNED:
        raise DomainValidationError("O Mercado Pago recusou o estorno.", details={"status_code": 200, "status": status})
    if status not in _RETURNED:
        if provider_id:
            db.execute(
                update(PaymentRefund)
                .where(PaymentRefund.id == refund.id, PaymentRefund.status == "processing")
                .values(provider_refund_id=provider_id)
            )
            db.commit()
        raise ExternalServiceError("O Mercado Pago ainda não concluiu o estorno.")
    return provider_id


def _call_provider(
    db: Session,
    settings: Settings,
    *,
    refund: PaymentRefund,
    tx: PaymentTransaction,
    full: bool,
    transport: httpx.BaseTransport | None,
) -> str:
    """Pede a devolucao e retorna o id dela. Sem resposta clara, o registro segue em andamento."""
    if _is_simulated(db, tx):
        return f"SBX-REFUND-{refund.id}"
    body = {} if full else {"amount": float(refund.amount)}
    response = _request(db, settings, refund=refund, tx=tx, transport=transport, body=body)
    if response.status_code >= 500 or response.status_code in {408, 409, 423, 429}:
        raise ExternalServiceError("O Mercado Pago não confirmou o estorno.")
    if response.status_code >= 400:
        raise DomainValidationError(
            "O Mercado Pago recusou o estorno. Verifique o saldo da conta e o prazo do pagamento.",
            details={"status_code": response.status_code},
        )
    return _finished_id(db, refund, response.json())


def _find_at_provider(
    db: Session,
    settings: Settings,
    *,
    refund: PaymentRefund,
    tx: PaymentTransaction,
    transport: httpx.BaseTransport | None,
) -> dict[str, Any] | None:
    """O estorno deste registro no Mercado Pago, se ele existe la. Sem resposta clara, levanta erro."""
    response = _request(db, settings, refund=refund, tx=tx, transport=transport)
    if response.status_code != 200:
        raise ExternalServiceError("O Mercado Pago não mostrou os estornos deste pagamento.")
    data = response.json()
    items = [data] if isinstance(data, dict) and "id" in data else data
    if not isinstance(items, list) or not all(isinstance(item, dict) and item.get("id") for item in items):
        raise ExternalServiceError("O Mercado Pago respondeu de um jeito que a loja não entende.")
    if refund.provider_refund_id:
        same = next((item for item in items if str(item["id"]) == refund.provider_refund_id), None)
        if same is None:
            raise ExternalServiceError("O Mercado Pago não mostrou o estorno que estava em análise.")
        return same
    ours = set(
        db.scalars(
            select(PaymentRefund.provider_refund_id).where(
                PaymentRefund.provider_payment_id == refund.provider_payment_id, PaymentRefund.id != refund.id
            )
        )
    )
    # Outro do mesmo valor, feito antes deste pedido, nao e este (um minuto de folga entre os relogios)
    since = as_utc(refund.created_at) - timedelta(minutes=1)
    try:
        return next(
            (
                item
                for item in items
                if str(item["id"]) not in ours
                and str(item.get("status") or "approved") not in _NOT_RETURNED
                and Decimal(str(item.get("amount"))).quantize(_CENT) == Decimal(refund.amount)
                and (not item.get("date_created") or as_utc(datetime.fromisoformat(item["date_created"])) >= since)
            ),
            None,
        )
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ExternalServiceError("O Mercado Pago respondeu de um jeito que a loja não entende.") from exc


def _check_then_repeat(
    db: Session,
    settings: Settings,
    *,
    refund: PaymentRefund,
    tx: PaymentTransaction,
    full: bool,
    transport: httpx.BaseTransport | None,
) -> str:
    """Conclui um estorno interrompido: usa o que ja foi feito la e so repete o que nao existe."""
    if not _is_simulated(db, tx):
        found = _find_at_provider(db, settings, refund=refund, tx=tx, transport=transport)
        if found is not None:
            return _finished_id(db, refund, found)
        if as_utc(refund.created_at) < utc_now() - _SAFE_TO_REPEAT:
            raise DomainValidationError(
                "O Mercado Pago não mostra este estorno, e já passou o prazo para repetir com segurança. "
                "Abra o pedido e informe se o dinheiro voltou."
            )
    return _call_provider(db, settings, refund=refund, tx=tx, full=full, transport=transport)


def _apply_refund(
    db: Session,
    *,
    refund_id: int,
    order: Order,
    provider_refund_id: str,
    actor: User | None,
    channel: str,
    audit: dict[str, Any],
    action: str = "payment.refund_approved",
    checked: str | None = None,
) -> list[PendingOrderNotice]:
    """Marca como devolvido uma unica vez, ajusta o pedido e grava os avisos. Vazio = outra requisicao ja fez."""
    # Mesma ordem de travas da conciliacao (transacao -> pedido)
    tx = db.scalar(
        select(PaymentTransaction)
        .where(PaymentTransaction.order_id == order.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    # `failed` tambem vale: se outra tentativa foi recusada e esta passou, o dinheiro saiu
    claimed = db.execute(
        update(PaymentRefund)
        .where(PaymentRefund.id == refund_id, PaymentRefund.status != "approved")
        .values(status="approved", provider_refund_id=provider_refund_id or None, error_detail=None)
    )
    if claimed.rowcount != 1 or tx is None:
        db.rollback()
        return []
    db.refresh(order, with_for_update=True)
    before = {"status": order.status, "payment_status": order.payment_status}
    if refunded_total(db, order.id) >= Decimal(tx.amount):
        tx.status = "refunded"
        mp.apply_full_refund_to_order(db, order)
    else:
        tx.status_detail = "partially_refunded"
    refund = db.get(PaymentRefund, refund_id, populate_existing=True)
    assert refund is not None
    record_audit_log(
        db,
        action=action,
        entity_type="order",
        entity_id=order.order_number,
        actor_user=actor,
        actor_channel=channel,
        before_data=before,
        after_data={
            "status": order.status,
            "payment_status": order.payment_status,
            "amount": str(refund.amount),
            "reason": refund.reason,
            "provider_refund_id": provider_refund_id,
            **({"mercadopago_check": checked} if checked else {}),
        },
        **audit,
    )
    notices = queue_refund(db, order, refund)
    db.commit()
    return notices


def _was_refused(exc: DomainValidationError, *, repeated: bool) -> bool:
    """A recusa encerra o estorno? Na repeticao, so se o Mercado Pago avaliou o proprio pedido de estorno.

    Conta desconectada ou token recusado nao dizem nada sobre a primeira tentativa, que pode ter devolvido.
    """
    return not repeated or (exc.details or {}).get("status_code") not in {None, 401, 403}


def _conclude(
    db: Session,
    settings: Settings,
    *,
    refund: PaymentRefund,
    order: Order,
    tx: PaymentTransaction,
    repeated: bool,
    actor: User | None,
    channel: str,
    audit: dict[str, Any],
    mp_transport: httpx.BaseTransport | None,
    wuzapi_transport: httpx.BaseTransport | None,
) -> None:
    """Pede a devolucao e registra o desfecho uma unica vez.

    A chave do pedido foi gravada antes. Se a internet cair, a repeticao usa a mesma chave e o
    dinheiro nao volta duas vezes.
    """
    refund_id, amount, reason = refund.id, Decimal(refund.amount), refund.reason
    # Valor cheio vai sem `amount`: e o formato do estorno total
    full = amount == Decimal(tx.amount)
    try:
        ask = _check_then_repeat if repeated else _call_provider
        provider_id = ask(db, settings, refund=refund, tx=tx, full=full, transport=mp_transport)
    except DomainValidationError as exc:
        db.rollback()
        if not _was_refused(exc, repeated=repeated):
            raise
        refused = db.execute(
            update(PaymentRefund)
            .where(PaymentRefund.id == refund_id, PaymentRefund.status == "processing")
            .values(status="failed", error_detail=exc.message[:300])
        )
        if refused.rowcount == 1:
            record_audit_log(
                db,
                action="payment.refund_failed",
                entity_type="order",
                entity_id=order.order_number,
                actor_user=actor,
                actor_channel=channel,
                after_data={"amount": str(amount), "reason": reason, **(exc.details or {})},
                **audit,
            )
        db.commit()
        raise
    except (ExternalServiceError, httpx.HTTPError, ValueError) as exc:
        # O dinheiro pode ter saido: fica em andamento e a proxima tentativa usa a mesma chave
        db.rollback()
        logger.warning("Estorno sem confirmacao (%s)", type(exc).__name__)
        raise ExternalServiceError(
            "O Mercado Pago não confirmou o estorno. Tente de novo em instantes: "
            "a mesma devolução não será feita duas vezes."
        ) from exc
    notices = _apply_refund(
        db,
        refund_id=refund_id,
        order=order,
        provider_refund_id=provider_id,
        actor=actor,
        channel=channel,
        audit=audit,
    )
    deliver_notices(db, settings, notices, wuzapi_transport=wuzapi_transport)
    tell_order_is_over(db, settings, order, wuzapi_transport=wuzapi_transport)


def refund_order(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    amount: Decimal | None,
    reason: str,
    actor: User,
    audit: dict[str, Any],
    repeat_id: int | None = None,
    mp_transport: httpx.BaseTransport | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Estorna um pedido pago. Quem chama ja validou o papel e um codigo 2FA novo.

    `repeat_id`: o estorno sem resposta que a pessoa quer repetir. Se ele ja terminou, nenhum outro e aberto.
    """
    # Lido uma vez so, antes de tudo: se terminar no meio, repetir a mesma chave nao devolve de novo
    pending = _processing_refund(db, order.id)
    value = validate_refund_request(db, order, amount, repeat_id=repeat_id)
    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    assert tx is not None
    if pending is not None:
        db.refresh(pending)
        if pending.status != "processing":
            raise DomainValidationError(_ALREADY_FINISHED)
    _conclude(
        db,
        settings,
        refund=pending or _open_refund(db, order=order, tx=tx, amount=value, reason=reason, actor=actor),
        order=order,
        tx=tx,
        repeated=pending is not None,
        actor=actor,
        channel="admin_web",
        audit=audit,
        mp_transport=mp_transport,
        wuzapi_transport=wuzapi_transport,
    )
    db.refresh(order)
    return {
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "refunded_now": float(value),
        **refund_summary(db, order),
    }


def refund_to_close(db: Session, order: Order) -> PaymentRefund:
    """O estorno que uma pessoa pode encerrar. Confere antes de gastar o codigo 2FA."""
    refund = _processing_refund(db, order.id)
    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    if refund is None or not _can_be_closed(db, refund, tx):
        raise DomainValidationError(
            "Este pedido não tem estorno parado para encerrar. Atualize a página: o sistema ainda confere sozinho."
        )
    return refund


def close_stuck_refund(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    returned: bool,
    outside: bool = False,
    actor: User,
    audit: dict[str, Any],
    mp_transport: httpx.BaseTransport | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Uma pessoa diz se o dinheiro voltou. O Mercado Pago, quando responde, vale mais que a palavra dela.

    `outside`: o dinheiro voltou por outro meio, e por isso o Mercado Pago nao mostra o estorno.
    """
    refund = refund_to_close(db, order)
    refund_id, amount = refund.id, refund.amount
    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    assert tx is not None
    found, checked = None, "unavailable"
    try:
        found = _find_at_provider(db, settings, refund=refund, tx=tx, transport=mp_transport)
        checked = "found" if found else "not_found"
    except (AlphatrixBaseError, httpx.HTTPError, ValueError):
        db.rollback()
    confirmed = found is not None and str(found.get("status") or "approved") in _RETURNED
    if found is not None and not confirmed and not returned:
        raise DomainValidationError("O Mercado Pago ainda está analisando este estorno. Aguarde e confira mais tarde.")
    if not returned and checked == "unavailable" and _account_is_here(db, tx):
        # Um novo estorno sairia em seguida: sem a resposta, o cliente pode receber duas vezes
        raise DomainValidationError(
            "O Mercado Pago não respondeu, então não dá para confirmar que o dinheiro não voltou. Tente mais tarde."
        )
    if returned and checked == "not_found" and not outside:
        raise DomainValidationError(
            "O Mercado Pago não mostra este estorno. Se o dinheiro voltou por outro meio, marque essa opção "
            "e confirme com um código novo."
        )
    if confirmed or returned:
        notices = _apply_refund(
            db,
            refund_id=refund_id,
            order=order,
            provider_refund_id=str(found["id"]) if found else refund.provider_refund_id or "",
            actor=actor,
            channel="admin_web",
            audit=audit,
            action="payment.refund_approved" if confirmed else "payment.refund_marked_returned",
            checked=checked,
        )
        deliver_notices(db, settings, notices, wuzapi_transport=wuzapi_transport)
        tell_order_is_over(db, settings, order, wuzapi_transport=wuzapi_transport)
    else:
        closed = db.execute(
            update(PaymentRefund)
            .where(PaymentRefund.id == refund_id, PaymentRefund.status == "processing")
            .values(status="failed", error_detail="Encerrado pela loja: o dinheiro não voltou.")
        )
        if closed.rowcount != 1:
            db.rollback()
            raise DomainValidationError("Este estorno já foi encerrado. Atualize a página.")
        record_audit_log(
            db,
            action="payment.refund_marked_not_returned",
            entity_type="order",
            entity_id=order.order_number,
            actor_user=actor,
            actor_channel="admin_web",
            after_data={"amount": str(amount), "mercadopago_check": checked},
            **audit,
        )
        db.commit()
    db.refresh(order)
    return {
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "returned": confirmed or returned,
        "confirmed_by_mercadopago": confirmed,
        **refund_summary(db, order),
    }


def finish_interrupted_refunds(
    db: Session,
    settings: Settings,
    *,
    mp_transport: httpx.BaseTransport | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
) -> int:
    """Conclui os estornos que sairam para o Mercado Pago e ficaram sem desfecho aqui. Devolve quantos."""
    now = utc_now()
    stuck = (
        PaymentRefund.status == "processing",
        PaymentRefund.updated_at <= now - _STUCK_AFTER,
        or_(PaymentRefund.created_at >= now - _SAFE_TO_REPEAT, PaymentRefund.updated_at <= now - _OLD_CHECK_EVERY),
    )
    found = db.scalars(
        select(PaymentRefund.id)
        .where(*stuck)
        .order_by(PaymentRefund.updated_at)
        .limit(_BATCH)
    ).all()
    finished = 0
    for refund_id in found:
        try:
            # Remarcar o horario reserva a vez: dois processos nao repetem o mesmo estorno juntos
            mine = db.execute(
                update(PaymentRefund)
                .where(PaymentRefund.id == refund_id, *stuck)
                .values(updated_at=utc_now())
                .execution_options(synchronize_session=False)
            )
            db.commit()
            refund = db.get(PaymentRefund, refund_id, populate_existing=True)
            if mine.rowcount != 1 or refund is None:
                continue
            order = db.get(Order, refund.order_id, populate_existing=True)
            tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == refund.order_id))
            if order is None or tx is None:
                continue
            _conclude(
                db,
                settings,
                refund=refund,
                order=order,
                tx=tx,
                repeated=True,
                actor=db.get(User, refund.requested_by_user_id) if refund.requested_by_user_id else None,
                channel="system",
                audit={},
                mp_transport=mp_transport,
                wuzapi_transport=wuzapi_transport,
            )
            finished += 1
        except ExternalServiceError:
            # Sem resposta clara, ja registrada no log: a proxima volta repete com a mesma chave
            db.rollback()
        except Exception as exc:
            # Um estorno com problema nao pode parar os outros nem o processo de fundo
            db.rollback()
            logger.warning("Estorno interrompido nao foi concluido (%s)", type(exc).__name__)
    return finished
