"""Pagamento dos pedidos pelo Mercado Pago: link de pagamento, avisos do webhook, estorno e pedidos vencidos."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import re
import secrets
import unicodedata
from typing import Any

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import Settings
from app.core.audit import record_audit_log
from app.database.base import utc_now
from app.database.models import (
    Inventory,
    MercadoPagoConnection,
    Order,
    PaymentRefund,
    PaymentTransaction,
    PendingOrderNotice,
    Reservation,
    WebhookProcessedEvent,
)
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
)
from app.logging_config import redact_sensitive_text
from app.services.cart_service import PIX_WAITING_DETAIL, is_awaiting_slow_payment, remove_purchased_items
from app.services.mercadopago_account import as_utc, get_active_mp_connection, list_known_connections
from app.services.mercadopago_connection import (
    MP_API_BASE,
    _fetch_mp_user_profile,
    is_local_url,
    get_valid_access_token,
    payment_connections,
)
from app.services.order_notice_queue import (
    PAID_STAFF,
    PAYMENT_REVIEW,
    deliver_notices,
    queue_paid_order,
    queue_payment_review,
)
from app.services.security import decrypt_secret
from app.services.store_config_service import get_store_settings_snapshot

logger = logging.getLogger(__name__)

# Folga entre o fim do link de pagamento e o cancelamento local, para o webhook final chegar
_ORDER_EXPIRY_GRACE = timedelta(minutes=5)
# Boleto/lotérica e análise antifraude levam dias: aguardam o desfecho do provedor até este teto
_SLOW_PAYMENT_MAX_HOLD = timedelta(days=7)
# O Pix vence em 24h por padrao: segurar o estoque por 7 dias seria a toa (1h de folga para o aviso)
_PIX_MAX_HOLD = timedelta(hours=25)
_DISPUTE_STATUSES = frozenset({"charged_back", "in_mediation"})
_ONLINE_PAYMENT_METHODS = ("mercadopago_sandbox", "mercadopago_pix", "mercadopago_checkout")


def _payment_origin(row: PaymentTransaction) -> str:
    """De onde veio o pagamento: `real`, `sandbox` (credencial de teste) ou `simulacao` (local)."""
    if (row.raw_metadata_json or {}).get("connection_mode") == "local_sandbox":
        return "simulacao"
    return "real" if row.environment == "production" else "sandbox"


def simulated_order_ids(db: Session, order_ids: list[int]) -> set[int]:
    """Pedidos pagos na conta simulada da loja, que nunca passaram pelo Mercado Pago."""
    if not order_ids:
        return set()
    rows = db.scalars(select(PaymentTransaction).where(PaymentTransaction.order_id.in_(order_ids)))
    return {row.order_id for row in rows if _payment_origin(row) == "simulacao"}


def payment_summary(db: Session, *, since: datetime) -> dict[str, Any]:
    """Resumo dos pagamentos online desde `since`. Teste e simulacao ficam fora dos valores."""
    paid = waiting = refunded = Decimal("0.00")
    paid_count = waiting_count = test_count = 0
    real_orders: list[int] = []
    for row in db.scalars(select(PaymentTransaction).where(PaymentTransaction.created_at >= since)):
        if _payment_origin(row) != "real":
            test_count += 1
            continue
        real_orders.append(row.order_id)
        if row.status in {"approved", "refunded"}:
            paid += Decimal(row.amount)
            paid_count += 1
        elif row.status in {"pending", "in_process"}:
            waiting += Decimal(row.amount)
            waiting_count += 1
    if real_orders:
        refunded = Decimal(
            db.scalar(
                select(func.coalesce(func.sum(PaymentRefund.amount), 0)).where(
                    PaymentRefund.order_id.in_(real_orders), PaymentRefund.status == "approved"
                )
            )
            or 0
        )
    return {
        "paid": f"{paid:.2f}",
        "paid_count": paid_count,
        "waiting": f"{waiting:.2f}",
        "waiting_count": waiting_count,
        "refunded": f"{refunded:.2f}",
        "test_count": test_count,
    }


def list_payment_transactions(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(PaymentTransaction)
        .order_by(PaymentTransaction.created_at.desc(), PaymentTransaction.id.desc())
        .limit(max(1, min(limit, 100)))
    ).all()
    return [
        {
            "id": row.id,
            "provider": row.provider,
            "environment": row.environment,
            "origin": _payment_origin(row),
            "order_id": row.order_id,
            "external_reference": row.external_reference,
            "preference_id": row.preference_id,
            "provider_payment_id": row.provider_payment_id,
            "payment_method": row.payment_method,
            "amount": f"{Decimal(row.amount):.2f}",
            "currency": row.currency,
            "status": row.status,
            "status_detail": row.status_detail,
            "checkout_url": row.checkout_url,
            "payer_email": row.payer_email,
            "created_at": as_utc(row.created_at).isoformat() if row.created_at else None,
        }
        for row in rows
    ]


def _fetch_payment(
    db: Session,
    settings: Settings,
    payment_id: str,
    *,
    seller_hint: str | None,
    transport: httpx.BaseTransport | None,
) -> tuple[dict[str, Any], MercadoPagoConnection] | None:
    """Consulta o pagamento na API; apos uma troca de conta, pedidos antigos so existem na anterior."""
    connections = payment_connections(db, settings, seller_hint=seller_hint)
    if not connections:
        return None
    last_status = 0
    try:
        for conn in connections:
            token = get_valid_access_token(db, settings, conn, transport=transport)
            with httpx.Client(timeout=15.0, transport=transport) as client:
                resp = client.get(
                    f"{MP_API_BASE}/v1/payments/{payment_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                last_status = resp.status_code
                if last_status in {401, 403, 404}:
                    continue
                if last_status >= 400:
                    break
                data = resp.json()
                if not conn.mp_user_id:
                    # Conexoes antigas podem nao ter guardado o vendedor: descobre pelo proprio token
                    profile = _fetch_mp_user_profile(client, token)
                    conn.mp_user_id = str(profile.get("id") or "").strip() or None
                return data, conn
    except (httpx.HTTPError, ValueError) as exc:
        raise ExternalServiceError(
            f"Erro ao consultar Mercado Pago /v1/payments: {type(exc).__name__}"
        ) from exc
    raise ExternalServiceError(
        f"Falha ao consultar pagamento {payment_id} no Mercado Pago.",
        details={"status_code": last_status},
    )


def _preference_items(order: Order) -> list[dict[str, Any]]:
    """Itens da cobranca. O Checkout Pro nao aceita valor negativo: com desconto, os produtos viram uma linha so."""

    def line(item_id: str, title: str, quantity: int, price: Decimal) -> dict[str, Any]:
        return {
            "id": item_id,
            "title": title,
            "quantity": quantity,
            "unit_price": float(price.quantize(Decimal("0.01"))),
            "currency_id": "BRL",
        }

    discount = Decimal(order.discount_amount or 0)
    if discount > 0:
        title = f"Pedido {order.order_number} (cupom {order.coupon_code})"
        items = [line(order.order_number, title, 1, Decimal(order.subtotal) - discount)]
    else:
        items = [
            line(it.product_sku, it.product_name[:250], int(it.quantity), Decimal(it.unit_price)) for it in order.items
        ]
    if Decimal(order.shipping_fee) > Decimal("0.00"):
        items.append(line("FRETE", "Frete / Entrega", 1, Decimal(order.shipping_fee)))
    return items


def _preference_body(
    db: Session,
    settings: Settings,
    conn: MercadoPagoConnection,
    order: Order,
    *,
    payer_email: str,
    base: str,
    notification_url: str | None,
) -> dict[str, Any]:
    """O pedido de link enviado ao Mercado Pago."""
    back = f"{base}/checkout/mercadopago/retorno?order_number={order.order_number}&result="
    body: dict[str, Any] = {
        "items": _preference_items(order),
        "external_reference": order.order_number,
        "back_urls": {result: f"{back}{result}" for result in ("success", "pending", "failure")},
        # Nome na fatura do cartao: o da loja, sem acento e com no maximo 13 letras
        "statement_descriptor": _statement_name(db),
        # O link deixa de aceitar pagamento antes de o pedido expirar e devolver o estoque
        "expires": True,
        "expiration_date_to": (
            as_utc(order.created_at) + timedelta(minutes=settings.mercadopago_order_ttl_minutes)
        ).isoformat(timespec="milliseconds"),
    }
    # Em teste, o e-mail real do cliente misturaria uma parte real com um vendedor de teste
    if not conn.sandbox_enabled:
        body["payer"] = {"email": payer_email}
    # O Mercado Pago so aceita retorno automatico para URL publica HTTPS
    if base.lower().startswith("https://") and not is_local_url(base):
        body["auto_return"] = "approved"
    if notification_url and not is_local_url(notification_url):
        body["notification_url"] = notification_url
    return body


def _send_preference(
    db: Session,
    conn: MercadoPagoConnection,
    order: Order,
    body: dict[str, Any],
    *,
    access_token: str,
    transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """Pede o link ao Mercado Pago. A falha fica anotada na conexao, para o painel."""
    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            resp = client.post(
                f"{MP_API_BASE}/checkout/preferences",
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                    # Pedido repetido por falha de rede devolve o mesmo link, e nao um segundo
                    "X-Idempotency-Key": f"checkout-{order.order_number}",
                },
                json=body,
            )
            if resp.status_code >= 400:
                conn.last_error = f"HTTP {resp.status_code}: {resp.text[:250]}"
                db.commit()
                logger.warning(
                    "Mercado Pago recusou o link de pagamento (HTTP %s): %s",
                    resp.status_code,
                    redact_sensitive_text(resp.text)[:250],
                )
                mode_label = "Sandbox" if conn.sandbox_enabled else "online"
                raise ExternalServiceError(
                    f"Mercado Pago recusou a criação do checkout {mode_label}.",
                    details={"status_code": resp.status_code, "body": resp.text[:250]},
                )
            return resp.json()
    except ExternalServiceError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        safe_err = redact_sensitive_text(str(exc))
        conn.last_error = safe_err[:250]
        db.commit()
        raise ExternalServiceError(
            f"Falha ao comunicar com Checkout Mercado Pago: {safe_err}"
        ) from exc


def _checkout_link(conn: MercadoPagoConnection, access_token: str, preference: dict[str, Any]) -> str:
    """O Mercado Pago aposentou o `sandbox_init_point`: conta de teste com APP_USR- usa o `init_point`.
    So os tokens antigos, com TEST-, continuam no endereco de sandbox.
    """
    init_point = str(preference.get("init_point") or "").strip()
    legacy_sandbox_url = str(preference.get("sandbox_init_point") or "").strip()
    uses_legacy_token = conn.sandbox_enabled and access_token.upper().startswith("TEST-")
    checkout_url = (legacy_sandbox_url or init_point) if uses_legacy_token else init_point
    if not checkout_url:
        raise ExternalServiceError("Mercado Pago não retornou URL de pagamento (init_point).")
    return checkout_url


def _save_transaction(
    db: Session,
    conn: MercadoPagoConnection,
    order: Order,
    *,
    environment: str,
    preference_id: str | None,
    status_detail: str,
    checkout_url: str,
    payer_email: str,
) -> PaymentTransaction:
    tx = PaymentTransaction(
        provider="mercadopago",
        environment=environment,
        order_id=order.id,
        external_reference=order.order_number,
        preference_id=preference_id,
        payment_method=order.payment_method,
        amount=Decimal(order.total_amount).quantize(Decimal("0.01")),
        currency="BRL",
        status="pending",
        status_detail=status_detail,
        checkout_url=checkout_url,
        payer_email=payer_email,
        raw_metadata_json={
            "connection_mode": conn.connection_mode,
            "mp_user_id": conn.mp_user_id,
        },
        idempotency_key=order.idempotency_key,
    )
    db.add(tx)
    db.commit()
    db.refresh(tx)
    return tx


def create_mercadopago_preference_for_order(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    payer_email: str,
    back_base_url: str,
    notification_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> PaymentTransaction:
    """Cria o link de pagamento do pedido. Se ja existe um, devolve o mesmo."""
    existing = db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.order_id == order.id)
    )
    if existing is not None:
        return existing

    conn = get_active_mp_connection(db)
    if conn is None or not conn.checkout_enabled:
        raise ConfigurationError(
            "Integração com Mercado Pago não conectada ou desativada no painel /admin -> Integrações."
        )
    if conn.connection_mode == "local_sandbox":
        return _save_transaction(
            db,
            conn,
            order,
            environment="sandbox",
            preference_id=f"MP-SBX-PREF-{secrets.token_hex(5).upper()}",
            status_detail="awaiting_sandbox_action",
            checkout_url=f"/pagamento-simulado/{order.order_number}",
            payer_email=payer_email,
        )

    environment = "sandbox" if conn.sandbox_enabled else "production"
    access_token = get_valid_access_token(db, settings, conn, transport=transport)
    if not access_token:
        raise ConfigurationError("Token de acesso do Mercado Pago indisponível.")
    body = _preference_body(
        db,
        settings,
        conn,
        order,
        payer_email=payer_email,
        base=back_base_url.rstrip("/"),
        notification_url=notification_url,
    )
    preference = _send_preference(db, conn, order, body, access_token=access_token, transport=transport)
    checkout_url = _checkout_link(conn, access_token, preference)
    conn.last_error = None
    conn.last_sync_at = utc_now()
    return _save_transaction(
        db,
        conn,
        order,
        environment=environment,
        preference_id=str(preference.get("id") or "").strip() or None,
        status_detail="preference_created",
        checkout_url=checkout_url,
        payer_email=payer_email,
    )


def verify_mercadopago_webhook_signature(
    *,
    x_signature: str | None,
    x_request_id: str | None = None,
    data_id: str | None,
    webhook_secret: str | None,
) -> bool:
    """Confere se o aviso veio mesmo do Mercado Pago."""
    secret = (webhook_secret or "").strip()
    if not secret:
        return False
    if not x_signature or not data_id:
        return False

    ts_val = ""
    v1_val = ""
    for part in x_signature.split(","):
        piece = part.strip()
        if piece.startswith("ts="):
            ts_val = piece[3:].strip()
        elif piece.startswith("v1="):
            v1_val = piece[3:].strip()
    if not ts_val or not v1_val:
        return False

    # Formato do Mercado Pago: `id:[data.id];request-id:[x-request-id];ts:[ts];`
    # ou variante legada `id:[data.id];request-timestamp:[ts];`. Aceitamos ambos com hmac.compare_digest.
    clean_id = str(data_id).lower()
    manifests: list[str] = []
    if x_request_id and x_request_id.strip():
        manifests.append(f"id:{clean_id};request-id:{x_request_id.strip()};ts:{ts_val};")
    manifests.append(f"id:{clean_id};request-timestamp:{ts_val};")

    for manifest in manifests:
        expected = hmac.new(
            secret.encode("utf-8"),
            manifest.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if hmac.compare_digest(expected.lower(), v1_val.lower()):
            return True
    return False


def resolve_webhook_secrets(db: Session, settings: Settings) -> list[str]:
    """Assinaturas aceitas: a do servidor e as das contas que a loja usa ou usou recentemente."""
    found = [
        decrypt_secret(conn.webhook_secret_enc, settings)
        for conn in list_known_connections(db)
        if conn.webhook_secret_enc and conn.access_token_enc
    ]
    if settings.mercadopago_webhook_secret is not None:
        found.append(settings.mercadopago_webhook_secret.get_secret_value().strip())
    return list(dict.fromkeys(secret for secret in found if secret))


def restore_order_inventory(db: Session, order: Order) -> None:
    """Pagamento que nao deu certo devolve os itens ao estoque."""
    for item in order.items:
        # A encomenda nunca saiu do estoque: so entra nele se ja chegou do fornecedor
        if item.on_request and order.supplier_arrived_at is None:
            continue
        db.execute(
            update(Inventory)
            .where(Inventory.product_id == item.product_id)
            .values(quantity_available=Inventory.quantity_available + int(item.quantity))
        )


def _try_debit_order_inventory(db: Session, order: Order) -> bool:
    """Baixa novamente o estoque de todos os itens, ou de nenhum se faltar saldo."""
    debited: list[tuple[int, int]] = []
    for item in sorted(order.items, key=lambda it: it.product_id):
        if item.on_request:
            continue
        qty = int(item.quantity)
        result = db.execute(
            update(Inventory)
            .where(
                Inventory.product_id == item.product_id,
                (Inventory.quantity_available - Inventory.quantity_reserved) >= qty,
            )
            .values(quantity_available=Inventory.quantity_available - qty)
        )
        if result.rowcount != 1:
            for product_id, debited_qty in debited:
                db.execute(
                    update(Inventory)
                    .where(Inventory.product_id == product_id)
                    .values(quantity_available=Inventory.quantity_available + debited_qty)
                )
            return False
        debited.append((item.product_id, qty))
    return True


def _record_payment_dispute(
    db: Session,
    settings: Settings,
    *,
    tx: PaymentTransaction,
    order: Order,
    payment_id: str | None,
    dispute_status: str,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """O cliente contestou a compra: registra e avisa a equipe uma vez. O que fazer com o produto, uma pessoa decide."""

    is_new = tx.status_detail != dispute_status
    notices: list[PendingOrderNotice] = []
    if is_new:
        tx.status_detail = dispute_status
        tx.provider_payment_id = payment_id or tx.provider_payment_id
        if dispute_status == "charged_back":
            tx.status = "refunded"
            order.payment_status = "refunded"
            if order.status == "pending":
                # Nada foi separado ainda: libera o estoque. Nos demais casos o produto pode ja ter saido.
                order.status = "cancelled"
                restore_order_inventory(db, order)
                db.execute(
                    update(Reservation)
                    .where(Reservation.order_id == order.id)
                    .values(status="cancelled")
                )
        elif tx.status not in {"approved", "refunded"}:
            tx.status = "in_process"
        record_audit_log(
            db,
            action=f"mercadopago.payment_{dispute_status}",
            entity_type="payment_transaction",
            entity_id=tx.id,
            after_data={
                "order_number": order.order_number,
                "order_status": order.status,
                "payment_status": order.payment_status,
                "provider_payment_id": tx.provider_payment_id,
            },
        )
        notices.append(
            queue_payment_review(
                db,
                order,
                payment_id=tx.provider_payment_id,
                reason=(
                    "o cliente contestou a compra e o valor foi retirado (chargeback)"
                    if dispute_status == "charged_back"
                    else "o cliente abriu uma reclamacao no Mercado Pago (mediacao)"
                ),
            )
        )
    db.commit()
    deliver_notices(db, settings, notices, wuzapi_transport=wuzapi_transport)
    return {
        "status": "dispute_recorded" if is_new else "dispute_already_recorded",
        "order_number": order.order_number,
        "order_status": order.status,
        "payment_status": order.payment_status,
        "requires_review": True,
    }


def cancel_unpaid_order(
    db: Session,
    order_id: int,
    *,
    tx_detail: str,
    audit_action: str,
    actor_channel: str,
    slow_payment_hold: timedelta | None = None,
    pix_hold: timedelta | None = None,
) -> str | None:
    """Cancela um pedido online nao pago e devolve o estoque uma unica vez.

    Pagamento lento em andamento segura o pedido por `slow_payment_hold` (None = sempre segura);
    o Pix, que vence antes, por `pix_hold`.
    """
    # Mesma ordem de travas da conciliacao (transacao -> pedido) para nao gerar deadlock
    tx = db.scalar(
        select(PaymentTransaction)
        .where(PaymentTransaction.order_id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    order = db.scalars(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).first()
    waiting_pix = tx is not None and tx.status_detail == PIX_WAITING_DETAIL
    hold = pix_hold if waiting_pix else slow_payment_hold
    if order is None or (
        is_awaiting_slow_payment(tx)
        and (hold is None or as_utc(order.created_at) > utc_now() - hold)
    ):
        db.rollback()
        return None

    # Loja e worker podem cancelar o mesmo pedido juntos: so um devolve o estoque
    claimed = db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.status == "pending",
            Order.payment_status == "pending",
        )
        .values(status="cancelled", payment_status="failed")
    )
    if claimed.rowcount != 1:
        db.rollback()
        return None

    restore_order_inventory(db, order)
    db.execute(
        update(Reservation)
        .where(Reservation.order_id == order_id, Reservation.status == "converted")
        .values(status="expired")
    )
    if tx is not None:
        tx.status = "cancelled"
        tx.status_detail = tx_detail
    record_audit_log(
        db,
        action=audit_action,
        entity_type="order",
        entity_id=order.order_number,
        actor_channel=actor_channel,
        after_data={"status": "cancelled", "payment_status": "failed"},
    )
    db.commit()
    return order.order_number


def _statement_name(db: Session) -> str:
    name = str(get_store_settings_snapshot(db).get("store_name") or "")
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9 ]", "", plain).strip().upper()[:13].strip() or "LOJA"


def apply_full_refund_to_order(db: Session, order: Order) -> None:
    """Valor todo devolvido: cancela o que ainda nao saiu e devolve ao estoque. Nao faz commit."""
    order.payment_status = "refunded"
    # O que ja saiu da loja so volta ao estoque quando alguem conferir o produto
    if order.status in {"pending", "confirmed", "preparing"}:
        order.status = "cancelled"
        restore_order_inventory(db, order)
        db.execute(
            update(Reservation).where(Reservation.order_id == order.id).values(status="cancelled")
        )


def cancel_order_by_store(db: Session, order: Order) -> bool:
    """Cancela a pedido da loja e devolve o estoque do que ainda nao saiu. Nao faz commit.

    O dinheiro nunca volta sozinho: devolve True quando a loja precisa estornar no Mercado Pago.
    """
    previous = order.status
    claimed = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.status == previous, Order.status != "cancelled")
        .values(status="cancelled")
    )
    if claimed.rowcount != 1:
        raise DomainValidationError("O pedido mudou enquanto era cancelado. Atualize a página.")
    db.refresh(order)
    if previous not in {"shipped", "delivered"}:
        restore_order_inventory(db, order)
    db.execute(
        update(Reservation)
        .where(Reservation.order_id == order.id, Reservation.status == "converted")
        .values(status="cancelled")
    )
    return order.payment_status == "paid"


def close_order_preference(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    transport: httpx.BaseTransport | None = None,
) -> None:
    """Fecha o link de pagamento de um pedido substituido. Se falhar, a conciliacao trata o pagamento."""
    tx = db.scalar(select(PaymentTransaction).where(PaymentTransaction.order_id == order.id))
    conn = get_active_mp_connection(db)
    if (
        tx is None
        or not tx.preference_id
        or conn is None
        or conn.connection_mode == "local_sandbox"
        or str((tx.raw_metadata_json or {}).get("mp_user_id") or "") != str(conn.mp_user_id or "")
    ):
        return
    token = get_valid_access_token(db, settings, conn, transport=transport)
    with httpx.Client(timeout=10.0, transport=transport) as client:
        client.put(
            f"{MP_API_BASE}/checkout/preferences/{tx.preference_id}",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "expires": True,
                "expiration_date_to": utc_now().isoformat(timespec="milliseconds"),
            },
        ).raise_for_status()


def expire_unpaid_online_orders(db: Session, settings: Settings) -> list[str]:
    """Cancela pedidos online nao pagos no prazo e devolve o estoque; retorna os numeros expirados."""

    now = utc_now()
    cutoff = now - timedelta(minutes=settings.mercadopago_order_ttl_minutes) - _ORDER_EXPIRY_GRACE
    candidate_ids = db.scalars(
        select(Order.id)
        .where(
            Order.status == "pending",
            Order.payment_status == "pending",
            Order.payment_method.in_(_ONLINE_PAYMENT_METHODS),
            Order.created_at <= cutoff,
        )
        .order_by(Order.id)
        .limit(200)
    ).all()

    expired: list[str] = []
    for order_id in candidate_ids:
        order_number = cancel_unpaid_order(
            db,
            order_id,
            tx_detail="order_expired_unpaid",
            audit_action="order.expired_unpaid",
            actor_channel="system_reaper",
            slow_payment_hold=_SLOW_PAYMENT_MAX_HOLD,
            # O cliente pode gerar o Pix ate o ultimo minuto do link
            pix_hold=timedelta(minutes=settings.mercadopago_order_ttl_minutes) + _PIX_MAX_HOLD,
        )
        if order_number is not None:
            expired.append(order_number)
    return expired


def _check_payment_matches_order(
    order: Order, tx: PaymentTransaction, conn: MercadoPagoConnection, payment: dict[str, Any], mp_status: str
) -> None:
    """Integridade financeira: vendedor, ambiente, moeda e valor conferidos antes de aprovar."""
    collector = payment.get("collector") if isinstance(payment.get("collector"), dict) else {}
    paid_seller = str(payment.get("collector_id") or collector.get("id") or "").strip()
    expected_seller = str((tx.raw_metadata_json or {}).get("mp_user_id") or conn.mp_user_id or "")
    seller_unknown = not paid_seller or not expected_seller
    if (seller_unknown and mp_status == "approved") or (
        not seller_unknown and paid_seller != expected_seller
    ):
        raise DomainValidationError(
            "O vendedor do pagamento não confere com a conta que gerou a cobrança.",
            details={"order_number": order.order_number},
        )
    if mp_status != "approved":
        return
    raw_currency = str(payment.get("currency_id") or "").strip().upper()
    raw_paid_amount = payment.get("transaction_amount")
    if tx.environment == "production" and payment.get("live_mode") is False:
        raise DomainValidationError(
            "Pagamento de teste não pode aprovar um pedido de produção.",
            details={"order_number": order.order_number},
        )
    if raw_currency != "BRL":
        raise DomainValidationError(
            "Moeda retornada pelo provedor de pagamento diverge de BRL.",
            details={"currency_id": raw_currency, "order_number": order.order_number},
        )
    if raw_paid_amount is None:
        raise DomainValidationError(
            "O Mercado Pago não informou o valor do pagamento.",
            details={"order_number": order.order_number},
        )
    paid_dec = Decimal(str(raw_paid_amount)).quantize(Decimal("0.01"))
    expected_dec = Decimal(order.total_amount).quantize(Decimal("0.01"))
    if paid_dec < expected_dec:
        raise DomainValidationError(
            "Valor confirmado pelo Mercado Pago é inferior ao total do pedido.",
            details={
                "paid_amount": str(paid_dec),
                "expected_amount": str(expected_dec),
                "order_number": order.order_number,
            },
        )


def _record_second_payment(
    db: Session,
    settings: Settings,
    *,
    tx: PaymentTransaction,
    order: Order,
    payment_id: str,
    mp_status: str,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """Pedido ja pago recebeu outro pagamento: guarda e chama a equipe, sem mexer no pedido."""
    metadata = dict(tx.raw_metadata_json or {})
    duplicates = list(metadata.get("duplicate_payment_ids") or [])
    is_new_duplicate = mp_status == "approved" and payment_id not in duplicates
    notices: list[PendingOrderNotice] = []
    if is_new_duplicate:
        metadata["duplicate_payment_ids"] = [*duplicates, payment_id]
        tx.raw_metadata_json = metadata
        record_audit_log(
            db,
            action="mercadopago.duplicate_payment",
            entity_type="payment_transaction",
            entity_id=tx.id,
            after_data={
                "order_number": order.order_number,
                "duplicate_payment_id": payment_id,
            },
        )
        notices.append(
            queue_payment_review(
                db,
                order,
                payment_id=payment_id,
                reason="o pedido ja estava pago e recebeu um segundo pagamento",
            )
        )
    db.commit()
    deliver_notices(db, settings, notices, wuzapi_transport=wuzapi_transport)
    return {
        "status": "duplicate_payment" if mp_status == "approved" else "ignored_other_payment",
        "order_number": order.order_number,
        "order_status": order.status,
        "payment_status": order.payment_status,
    }


def _apply_payment_to_order(
    db: Session, order: Order, mp_status: str, *, first_approval: bool, dispute_reversed: bool
) -> tuple[bool, str | None]:
    """Muda pedido, estoque, carrinho e reserva. Devolve se avisa o pedido pago e o motivo para conferir."""
    should_notify_approved = False
    review_reason: str | None = None
    if mp_status == "approved":
        newly_approved = first_approval and not dispute_reversed
        if dispute_reversed:
            review_reason = "a contestacao foi encerrada e o pagamento voltou a valer"
        if order.status == "pending":
            order.status = "confirmed"
        elif order.status == "cancelled" and newly_approved:
            # "failed" = cancelado pelo sistema, que ja devolveu o estoque. Cancelamento manual nao reabre.
            if order.payment_status != "failed":
                review_reason = "o pedido foi cancelado pela loja antes da aprovacao"
            elif _try_debit_order_inventory(db, order):
                order.status = "confirmed"
            else:
                review_reason = "o pedido expirou e nao ha mais estoque para atende-lo"
        order.payment_status = "paid"
        should_notify_approved = newly_approved and order.status != "cancelled"
        if newly_approved:
            remove_purchased_items(db, order)
    elif mp_status == "refunded":
        apply_full_refund_to_order(db, order)
    elif order.status != "cancelled":
        # Recusa vale para a tentativa, nao para o pedido: o cliente ainda pode pagar pelo mesmo link.
        # Quem encerra o pedido nao pago e devolve o estoque e expire_unpaid_online_orders.
        order.payment_status = "pending"

    linked_reservations = db.scalars(
        select(Reservation).where(Reservation.order_id == order.id)
    ).all()
    for resv in linked_reservations:
        if mp_status == "approved" and order.status != "cancelled":
            resv.status = "completed"
        elif mp_status == "refunded":
            resv.status = "cancelled"
    return should_notify_approved, review_reason


@dataclass
class _PaymentNews:
    """O que se sabe do pagamento: do aviso, da consulta ao Mercado Pago ou da simulacao."""

    status: str
    detail: str
    method: str | None
    reference: str | None
    payment_id: str | None
    conn: MercadoPagoConnection | None
    # Resposta da API; na simulacao nao ha
    answer: dict[str, Any] | None = None

    @property
    def is_local(self) -> bool:
        return self.conn is not None and self.conn.connection_mode == "local_sandbox"

    def read(self, fetched: tuple[dict[str, Any], MercadoPagoConnection]) -> None:
        """A resposta da API vale mais que o aviso."""
        self.answer, self.conn = fetched
        self.status = str(self.answer.get("status") or "pending").strip().lower()
        self.detail = str(self.answer.get("status_detail") or "").strip()[:120]
        self.method = str(self.answer.get("payment_method_id") or "").strip() or None
        self.reference = str(self.answer.get("external_reference") or "").strip().upper() or self.reference


def _is_known_event(db: Session, event_id: str) -> bool:
    return bool(
        db.scalar(
            select(WebhookProcessedEvent.id).where(
                WebhookProcessedEvent.provider == "mercadopago",
                WebhookProcessedEvent.event_id == event_id,
            )
        )
    )


def _remember_event(db: Session, event_id: str, raw_payload: dict[str, Any] | None) -> bool:
    """Falso quando outro processo ja registrou o mesmo aviso. O commit vem com a conciliacao."""
    try:
        db.add(
            WebhookProcessedEvent(
                provider="mercadopago",
                event_id=event_id,
                payload_hash=hashlib.sha256(
                    json.dumps(raw_payload or {}, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest(),
            )
        )
        db.flush()
    except IntegrityError:
        db.rollback()
        return False
    return True


def _lock_transaction(db: Session, news: _PaymentNews) -> PaymentTransaction | None:
    """Acha a cobranca pelo numero do pedido ou, sem ele, pelo pagamento."""
    for column, value in (
        (PaymentTransaction.external_reference, news.reference),
        (PaymentTransaction.provider_payment_id, news.payment_id),
    ):
        tx = (
            db.scalar(
                select(PaymentTransaction)
                .where(column == value)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if value
            else None
        )
        if tx is not None:
            return tx
    return None


def _lock_order(db: Session, order_id: int) -> Order | None:
    return (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.id == order_id)
            .with_for_update(of=Order)
            .execution_options(populate_existing=True)
        )
        .unique()
        .first()
    )


def _late_news(tx: PaymentTransaction, news: _PaymentNews, *, dispute_reversed: bool) -> str | None:
    """Aviso que chegou depois e nao pode desfazer o que ja foi concluido."""
    if tx.status in {"approved", "refunded"} and news.status in {"pending", "in_process", "rejected", "cancelled"}:
        return "ignored_already_approved"
    # Aviso antigo de "aprovado" que chegou depois do estorno do mesmo pagamento
    if (
        tx.status == "refunded"
        and news.status == "approved"
        and not dispute_reversed
        and tx.provider_payment_id == news.payment_id
    ):
        return "ignored_already_refunded"
    return None


def _update_transaction(tx: PaymentTransaction, news: _PaymentNews) -> None:
    tx.status = news.status
    if news.detail or tx.status_detail in _DISPUTE_STATUSES:
        tx.status_detail = news.detail or None
    if news.payment_id:
        tx.provider_payment_id = news.payment_id
    elif news.status and not tx.provider_payment_id:
        tx.provider_payment_id = f"SBX-PAY-{secrets.token_hex(5).upper()}"
    if news.method:
        tx.payment_method = news.method[:48]


def _settle_payment(
    db: Session,
    settings: Settings,
    tx: PaymentTransaction,
    order: Order,
    news: _PaymentNews,
    *,
    dispute_reversed: bool,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """Grava cobranca, pedido, historico e avisos de uma vez, e so entao envia as mensagens."""

    def snapshot() -> tuple[Any, ...]:
        return (tx.status, tx.status_detail, tx.provider_payment_id, order.status, order.payment_status)

    before, first_approval = snapshot(), tx.status != "approved"
    _update_transaction(tx, news)
    should_notify_approved, review_reason = _apply_payment_to_order(
        db, order, news.status, first_approval=first_approval, dispute_reversed=dispute_reversed
    )

    # Toque duplo ou aviso repetido de pagamento ja concluido: nada mudou, entao nao entra de novo no historico.
    # Cada recusa e uma tentativa do cliente e continua registrada.
    if before != snapshot() or review_reason is not None or news.status not in {"approved", "refunded"}:
        record_audit_log(
            db,
            action=f"mercadopago.payment_{news.status}",
            entity_type="payment_transaction",
            entity_id=tx.id,
            after_data={
                "order_number": order.order_number,
                "payment_status": order.payment_status,
                "order_status": order.status,
                "provider_payment_id": tx.provider_payment_id,
                "environment": tx.environment,
            },
        )
    # Na mesma transacao do pagamento: se o processo cair agora, o aviso sai depois
    pending = []
    if review_reason is not None:
        pending.append(queue_payment_review(db, order, payment_id=tx.provider_payment_id, reason=review_reason))
    if should_notify_approved:
        pending.extend(queue_paid_order(db, order))
    db.commit()

    sent = deliver_notices(db, settings, pending, wuzapi_transport=wuzapi_transport)
    return {
        "status": "processed",
        "order_number": order.order_number,
        "payment_status": order.payment_status,
        "order_status": order.status,
        "transaction_status": tx.status,
        "provider_payment_id": tx.provider_payment_id,
        "environment": tx.environment,
        "staff_notification": sent.get(PAID_STAFF) or sent.get(PAYMENT_REVIEW),
        "requires_review": review_reason is not None,
    }


def _reconcile_locked_order(
    db: Session,
    settings: Settings,
    tx: PaymentTransaction,
    order: Order,
    news: _PaymentNews,
    *,
    wuzapi_transport: httpx.BaseTransport | None,
) -> dict[str, Any]:
    """Decide o que o pagamento muda no pedido, com pedido e cobranca ja travados."""
    if news.answer is not None:
        _check_payment_matches_order(order, tx, news.conn, news.answer, news.status)

    # So a reversao do mesmo pagamento contestado; outro pagamento aprovado segue o fluxo normal
    dispute_reversed = (
        tx.status_detail == "charged_back"
        and news.status == "approved"
        and tx.provider_payment_id == news.payment_id
    )
    if (ignored := _late_news(tx, news, dispute_reversed=dispute_reversed)) is not None:
        db.commit()
        return {
            "status": ignored,
            "order_number": order.order_number,
            "order_status": order.status,
            "payment_status": order.payment_status,
        }

    # Pedido ja pago recebendo evento de OUTRO pagamento (o cliente pode tentar mais de uma vez)
    if (
        tx.status == "approved"
        and news.payment_id
        and tx.provider_payment_id
        and news.payment_id != tx.provider_payment_id
    ):
        return _record_second_payment(
            db,
            settings,
            tx=tx,
            order=order,
            payment_id=news.payment_id,
            mp_status=news.status,
            wuzapi_transport=wuzapi_transport,
        )
    if news.status in _DISPUTE_STATUSES:
        return _record_payment_dispute(
            db,
            settings,
            tx=tx,
            order=order,
            payment_id=news.payment_id,
            dispute_status=news.status,
            wuzapi_transport=wuzapi_transport,
        )
    return _settle_payment(
        db, settings, tx, order, news, dispute_reversed=dispute_reversed, wuzapi_transport=wuzapi_transport
    )


def reconcile_mercadopago_payment(
    db: Session,
    settings: Settings,
    *,
    data_id: str | None = None,
    external_reference: str | None = None,
    event_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
    local_simulation_status: str | None = None,
    local_payment_method: str | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    mp_transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Acerta o pedido com o que o Mercado Pago informou. O mesmo aviso duas vezes nao muda nada."""
    dedup_key = (event_id or "").strip()
    if dedup_key and _is_known_event(db, dedup_key):
        return {"status": "duplicate_ignored", "event_id": dedup_key}

    simulated = (local_simulation_status or "").strip().lower()
    news = _PaymentNews(
        status=simulated,
        detail="sandbox_simulated" if simulated else "",
        method=(local_payment_method or "").strip() or None,
        reference=(external_reference or "").strip().upper() or None,
        payment_id=(str(data_id).strip() if data_id else "") or None,
        conn=get_active_mp_connection(db),
    )
    if simulated and (not news.is_local or settings.app_env == "production"):
        raise AuthorizationError(
            "Ação de simulação local permitida apenas quando conectado em Modo Sandbox Local."
        )
    fetched = None
    if news.payment_id and not simulated and not news.is_local:
        fetched = _fetch_payment(
            db,
            settings,
            news.payment_id,
            # Apenas uma dica de qual conta consultar; quem decide o vendedor e a resposta da API
            seller_hint=str((raw_payload or {}).get("user_id") or "").strip() or None,
            transport=mp_transport,
        )
    # Registrado so depois da consulta: se ela falhar, o reenvio do Mercado Pago ainda vale
    if dedup_key and not _remember_event(db, dedup_key, raw_payload):
        return {"status": "duplicate_ignored", "event_id": dedup_key}

    if fetched is not None:
        news.read(fetched)
    elif not simulated:
        db.commit()
        return {"status": "ignored_no_payment_context"}
    if news.status not in {
        "approved", "rejected", "cancelled", "refunded", "in_process", "pending", *_DISPUTE_STATUSES
    }:
        news.status = "pending"

    tx = _lock_transaction(db, news)
    if tx is None:
        db.commit()
        return {"status": "ignored_order_not_found", "external_reference": news.reference}
    order = _lock_order(db, tx.order_id)
    if order is None:
        db.commit()
        return {"status": "ignored_order_missing", "external_reference": news.reference}
    return _reconcile_locked_order(db, settings, tx, order, news, wuzapi_transport=wuzapi_transport)


def sync_order_payment(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    wuzapi_transport: httpx.BaseTransport | None = None,
    mp_transport: httpx.BaseTransport | None = None,
) -> None:
    """Consulta o Mercado Pago pelo numero do pedido e concilia, sem depender do webhook."""
    seller = db.scalar(
        select(PaymentTransaction.raw_metadata_json).where(PaymentTransaction.order_id == order.id)
    )
    connections = payment_connections(
        db, settings, seller_hint=str((seller or {}).get("mp_user_id") or "") or None
    )
    active = get_active_mp_connection(db)
    if (
        not connections
        or (active is not None and active.connection_mode == "local_sandbox")
        or order.payment_status not in {"pending", "failed"}
        or order.payment_method not in _ONLINE_PAYMENT_METHODS
    ):
        return
    conn = connections[0]
    token = get_valid_access_token(db, settings, conn, transport=mp_transport)
    with httpx.Client(timeout=10.0, transport=mp_transport) as client:
        resp = client.get(
            f"{MP_API_BASE}/v1/payments/search",
            params={
                "external_reference": order.order_number,
                "sort": "date_created",
                "criteria": "desc",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        payments = [p for p in (resp.json().get("results") or []) if p.get("id")]
    if not payments:
        return
    # Mais recente primeiro, mas uma tentativa aprovada sempre prevalece sobre recusas
    chosen = next((p for p in payments if p.get("status") == "approved"), payments[0])
    reconcile_mercadopago_payment(
        db,
        settings,
        data_id=str(chosen["id"]),
        raw_payload={"user_id": conn.mp_user_id},
        wuzapi_transport=wuzapi_transport,
        mp_transport=mp_transport,
    )
