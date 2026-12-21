"""Despacho de avisos estruturados para responsaveis da loja via Wuzapi WhatsApp e log auditavel."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.models import NotificationDispatchLog, NotificationRecipient
from app.exceptions import DomainValidationError
from app.services.wuzapi_service import (
    add_recipient,
    build_wuzapi_client_from_db,
    list_recipients,
    sync_wuzapi_session_before_send,
)

logger = logging.getLogger(__name__)

# Mapeamento de event_type operacional para chave configurada de destinatarios
_EVENT_TO_RECIPIENT_TYPE: dict[str, str] = {
    "reservation": "sales_reservation",
    "sales_reservation": "sales_reservation",
    "exchange": "exchange",
    "receiving_delivery": "delivery_manager",
    "delivery_manager": "delivery_manager",
    "human_handoff": "human_handoff",
    "courier": "courier",
}


@dataclass(frozen=True)
class StaffNotification:
    """Aviso interno estruturado encaminhado para um setor responsavel da loja."""

    department: str
    event_type: str
    message: str
    reference_code: str | None = None
    channel: str = "wuzapi"
    dispatched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StaffNotificationAdapter(Protocol):
    """Contrato para envio desacoplado de notificacoes WhatsApp ou stub local em testes."""

    adapter_name: str

    def send(self, notification: StaffNotification) -> dict[str, Any]: ...


class SimulatedStaffWhatsAppAdapter:
    """Adaptador local usado quando nao ha sessao de banco/Wuzapi conectado."""

    adapter_name = "simulated_staff_whatsapp"

    def send(self, notification: StaffNotification) -> dict[str, Any]:
        payload = notification.to_dict()
        logger.info(
            "Staff notification dispatched [dept=%s, event=%s, ref=%s]: %s",
            notification.department,
            notification.event_type,
            notification.reference_code,
            notification.message,
        )
        return payload


_default_adapter: StaffNotificationAdapter = SimulatedStaffWhatsAppAdapter()


def _clean_line_value(value: str | None, fallback: str) -> str:
    """Normaliza campo de notificacao em linha unica limpa sem caracteres especiais decorativos."""
    cleaned = re.sub(r"[\r\n|#*•\[\]]+", " ", (value or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or fallback


def build_stock_reservation_message(
    *,
    customer_name: str | None,
    product_name: str,
    product_sku: str,
    quantity: int,
    reservation_code: str,
    customer_phone: str | None = None,
    payment_method: str | None = None,
    ttl_minutes: int | None = None,
    payment_link: str | None = None,
) -> str:
    """Monta mensagem linha por linha de reserva de venda para o responsavel de vendas."""
    who = _clean_line_value(customer_name, "Cliente do WhatsApp")
    phone_txt = _clean_line_value(customer_phone, "Não informado")
    pay_txt = _clean_line_value(payment_method, "Combinar pagamento/retirada")
    prod_txt = _clean_line_value(product_name, "Produto ALPHATRIX")
    sku_txt = _clean_line_value(product_sku, "")
    prod_label = f"{quantity}x {prod_txt} {sku_txt}".strip()
    lines = [
        "ALPHATRIX RESERVA DE VENDA",
        f"Codigo: {reservation_code}",
        f"Cliente: {who}",
        f"Telefone: {phone_txt}",
        f"Forma de pagamento: {pay_txt}",
        f"Produto: {prod_label}",
    ]
    if ttl_minutes is not None:
        lines.append(f"Prazo para pagamento: {int(ttl_minutes)} minutos (volta ao estoque se expirar)")
    if payment_link:
        lines.append(f"Consulta/Pagamento: {payment_link}")
    lines.append("Acao: Separar unidade no estoque e acompanhar pagamento ou retirada na loja")
    return "\n".join(lines)


def build_checkout_pickup_message(
    *,
    order_number: str,
    customer_name: str | None,
    customer_phone: str | None,
    payment_label: str,
    items_lines: list[str],
    total_amount_str: str,
    fulfillment_label: str = "Retirada na loja",
    notes: str | None = None,
) -> str:
    """Monta mensagem linha por linha do pedido/reserva da sacola para o setor de vendas."""
    who = _clean_line_value(customer_name, "Cliente do site")
    phone_txt = _clean_line_value(customer_phone, "Não informado")
    clean_items = [_clean_line_value(line, "") for line in items_lines if line]
    lines = [
        "ALPHATRIX PEDIDO RESERVA SACOLA",
        f"Pedido: {order_number}",
        f"Modalidade: {_clean_line_value(fulfillment_label, 'Retirada na loja')}",
        f"Cliente: {who}",
        f"Telefone: {phone_txt}",
        f"Pagamento previsto: {_clean_line_value(payment_label, 'Combinar na loja')}",
        f"Itens: {'; '.join(clean_items) if clean_items else 'Conforme pedido'}",
        f"Total: R$ {total_amount_str}",
    ]
    if notes and notes.strip():
        lines.append(f"Observacoes: {_clean_line_value(notes, '')}")
    lines.append("Acao: Separar itens e combinar pagamento/retirada com o cliente")
    return "\n".join(lines)


def build_courier_delivery_message(
    *,
    store_name: str,
    order_number: str,
    items: list[tuple[str, int]],
    pickup_address: str,
    delivery_address: str,
) -> str:
    """Monta mensagem exclusiva para entregadores apos venda concluida pelo carrinho."""
    clean_store = _clean_line_value(store_name, "ALPHATRIX").upper()
    clean_order = _clean_line_value(order_number, "-")
    clean_pickup = _clean_line_value(pickup_address, "Consulte o endereço da loja")
    clean_delivery = _clean_line_value(delivery_address, "Não informado")
    if len(items) == 1:
        prod_name = _clean_line_value(items[0][0], "Produto")
        qty_str = str(int(items[0][1]))
    elif items:
        prod_name = "; ".join(_clean_line_value(name, "Produto") for name, _qty in items)
        qty_str = "; ".join(f"{int(qty)}x {_clean_line_value(name, 'Produto')}" for name, qty in items)
    else:
        prod_name = "-"
        qty_str = "-"
    return "\n".join(
        [
            clean_store,
            "ENTREGA AGENDADA:",
            "",
            f"NUMERO DO PEDIDO: {clean_order}",
            f"NOME DO PRODUTO: {prod_name}",
            f"QUANTIDADE: {qty_str}",
            "",
            f"END. DE RETIRADA: {clean_pickup}",
            f"END. DE ENTREGA: {clean_delivery}.",
        ]
    )


def build_stock_exchange_message(
    *,
    customer_name: str,
    product_label: str,
    order_number: str,
    payment_method: str,
    defect_description: str,
    protocol: str,
    preferred_schedule: str | None = None,
    has_photo: bool = False,
    customer_phone: str | None = None,
) -> str:
    """Monta mensagem linha por linha e bem formulada de troca para o responsavel de trocas."""
    when_txt = _clean_line_value(preferred_schedule, "A combinar em horário comercial de Brasília")
    phone_txt = _clean_line_value(customer_phone, "Não informado")
    return "\n".join(
        [
            "ALPHATRIX SOLICITAÇÃO DE TROCA",
            f"Protocolo: {protocol}",
            f"Cliente: {_clean_line_value(customer_name, 'Não informado')}",
            f"Telefone: {phone_txt}",
            f"Pedido: {_clean_line_value(order_number, 'Não informado')}",
            f"Forma de pagamento: {_clean_line_value(payment_method, 'Não informado')}",
            f"Produto para troca: {_clean_line_value(product_label, 'Não informado')}",
            f"Motivo da troca: {_clean_line_value(defect_description, 'Não informado')}",
            f"Horario para pericia (Brasilia): {when_txt}",
            "Orientacao ao setor: Cliente orientado a levar o produto na embalagem original com nota fiscal para realizacao de pericia tecnica na loja, avaliando se o defeito e de fabricacao ou decorrente de mau uso.",
        ]
    )


def build_purchasing_delivery_message(
    *,
    delivery_id: int,
    date_label: str,
    start_time: str,
    end_time: str,
    company_name: str | None,
    driver_name: str | None,
    item_quantity: str | None,
    google_calendar_link: str | None = None,
) -> str:
    """Monta mensagem linha por linha de recebimento para o gestor da loja."""
    company = _clean_line_value(company_name, "Fornecedor")
    driver = _clean_line_value(driver_name, "Não informado")
    qty = _clean_line_value(item_quantity, "A conferir no recebimento")
    return "\n".join(
        [
            "ALPHATRIX AGENDAMENTO DE RECEBIMENTO",
            f"Agendamento: {delivery_id}",
            f"Empresa: {company}",
            f"Entregador: {driver}",
            f"Volumes: {qty}",
            f"Data: {date_label}",
            f"Horario: {start_time} as {end_time}",
            "Regra: Conferir Nota Fiscal no recebimento",
        ]
    )


def build_human_handoff_message(
    *,
    handoff_id: int,
    customer_phone: str | None,
    customer_name: str | None,
    reason: str,
    last_message: str | None = None,
    channel_label: str | None = None,
) -> str:
    """Monta mensagem linha por linha de solicitacao de atendimento humano no WhatsApp."""
    phone_txt = _clean_line_value(customer_phone, "Sessão web sem telefone capturado")
    who = _clean_line_value(customer_name, "Cliente ALPHATRIX")
    channel_txt = _clean_line_value(channel_label, "Atendimento Digital")
    reason_txt = _clean_line_value(reason, "Solicitou atendimento humano")
    msg_txt = _clean_line_value((last_message or "")[:220], "Cliente pediu atendente humano")
    return "\n".join(
        [
            "ALPHATRIX ATENDIMENTO HUMANO",
            f"Chamado: {handoff_id}",
            f"Cliente: {who}",
            f"WhatsApp do cliente: {phone_txt}",
            f"Canal: {channel_txt}",
            f"Motivo: {reason_txt}",
            f"Mensagem: {msg_txt}",
            "Acao: Entrar em contato com o cliente pelo WhatsApp",
        ]
    )


def extract_phone_from_jid(phone_jid: str | None) -> str | None:
    """Extrai telefone normalizado de um JID @s.whatsapp.net pareado no Wuzapi."""
    raw = (phone_jid or "").strip()
    if not raw or "@" not in raw:
        return None
    user_part, domain_part = raw.split("@", 1)
    if domain_part.lower() != "s.whatsapp.net":
        return None
    digits = re.sub(r"\D", "", user_part.split(":", 1)[0])
    return digits if 10 <= len(digits) <= 15 else None


def autofill_connected_recipients(
    db: Session,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Cadastra automaticamente o WhatsApp conectado para os setores ainda sem destinatario."""
    cfg_settings = settings or get_settings()
    _client, cfg = build_wuzapi_client_from_db(db, cfg_settings)
    phone = extract_phone_from_jid(cfg.phone_jid if cfg else None)
    if cfg is None or not cfg.logged_in or not phone:
        raise DomainValidationError(
            "Conecte e pareie o WhatsApp no card do Wuzapi antes de preencher os destinatários automaticamente."
        )

    created: list[str] = []
    for ev_type in ("sales_reservation", "exchange", "delivery_manager", "human_handoff"):
        existing = db.scalar(
            select(NotificationRecipient.id)
            .where(NotificationRecipient.event_type == ev_type)
            .limit(1)
        )
        if existing is None:
            add_recipient(
                db,
                event_type=ev_type,
                recipient_name="WhatsApp da Loja (Conectado)",
                whatsapp_phone=phone,
            )
            created.append(ev_type)

    return {
        "phone": phone,
        "created_event_types": created,
        "items": list_recipients(db),
    }


def _send_and_record_targets(
    *,
    targets: list[tuple[str, str]],
    mapped_type: str,
    department: str,
    reference_code: str | None,
    message: str,
    client: Any,
    db: Session,
    cfg: Any = None,
) -> tuple[int, list[dict[str, Any]]]:
    sent_count = 0
    delivery_results: list[dict[str, Any]] = []
    session_synced_once = False
    for rec_name, rec_phone in targets:
        log_status = "logged_only"
        err_msg: str | None = (
            "WhatsApp da loja (Wuzapi) não conectado/configurado no painel /admin."
            if client is None
            else None
        )
        ext_id: str | None = None
        provider_name = "wuzapi" if client is not None else "local_audit"
        if client is not None:
            try:
                api_res = client.send_text_message(phone=rec_phone, body=message)
                log_status = "sent"
                sent_count += 1
                err_msg = None
                if cfg is not None and not cfg.logged_in:
                    cfg.connected = True
                    cfg.logged_in = True
                inner = api_res.get("data") if isinstance(api_res.get("data"), dict) else api_res
                if isinstance(inner, dict) and inner.get("Id"):
                    ext_id = str(inner["Id"])
            except Exception as exc:
                err_low = str(exc).lower()
                retried = False
                if (
                    not session_synced_once
                    and any(tok in err_low for tok in ("not logged", "not connected", "no session", "disconnected"))
                ):
                    session_synced_once = True
                    if sync_wuzapi_session_before_send(db, client, cfg):
                        try:
                            api_res = client.send_text_message(phone=rec_phone, body=message)
                            log_status = "sent"
                            sent_count += 1
                            err_msg = None
                            retried = True
                            inner = api_res.get("data") if isinstance(api_res.get("data"), dict) else api_res
                            if isinstance(inner, dict) and inner.get("Id"):
                                ext_id = str(inner["Id"])
                        except Exception as retry_exc:
                            exc = retry_exc
                if not retried:
                    log_status = "pending_retry"
                    err_msg = f"[attempt 1/5] {str(exc)[:250]}"
                    logger.warning("Falha ao enviar Wuzapi para %s (%s): %s", rec_name, rec_phone, exc)
        db.add(
            NotificationDispatchLog(
                event_type=mapped_type,
                department=department,
                reference_code=reference_code,
                recipient_name=rec_name,
                recipient_phone=rec_phone,
                message=message,
                provider=provider_name,
                status=log_status,
                external_id=ext_id,
                error_message=err_msg,
            )
        )
        delivery_results.append(
            {
                "recipient": rec_name,
                "phone": rec_phone,
                "status": log_status,
                "error": err_msg,
            }
        )
    return sent_count, delivery_results


def dispatch_staff_notification(
    *,
    department: str,
    event_type: str,
    message: str,
    reference_code: str | None = None,
    adapter: StaffNotificationAdapter | None = None,
    db: Session | None = None,
    settings: Settings | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Despacha aviso aos destinatarios configurados no /admin via Wuzapi + registra auditoria."""
    if adapter is not None:
        notif = StaffNotification(
            department=department,
            event_type=event_type,
            message=message,
            reference_code=reference_code,
            channel=adapter.adapter_name,
            dispatched_at=datetime.now(timezone.utc).isoformat(),
        )
        return adapter.send(notif)

    dispatched_at = datetime.now(timezone.utc).isoformat()
    delivery_results: list[dict[str, Any]] = []
    sent_count = 0

    if db is not None:
        mapped_type = _EVENT_TO_RECIPIENT_TYPE.get(event_type, event_type)
        recipients = list(
            db.scalars(
                select(NotificationRecipient).where(
                    NotificationRecipient.event_type == mapped_type,
                    NotificationRecipient.is_active.is_(True),
                )
            ).all()
        )
        has_configured_rules = (
            db.scalar(
                select(NotificationRecipient.id)
                .where(NotificationRecipient.event_type == mapped_type)
                .limit(1)
            )
            is not None
        )
        cfg_settings = settings or get_settings()
        client, cfg = build_wuzapi_client_from_db(
            db, cfg_settings, transport=wuzapi_transport
        )

        targets: list[tuple[str, str]] = [
            (rec.recipient_name, rec.whatsapp_phone) for rec in recipients
        ]
        # Se nenhum destinatario foi configurado ainda e o Wuzapi esta pareado (sincroniza estado se preciso),
        # envia ao WhatsApp conectado da loja para evitar perda silenciosa do aviso (exceto entregadores)
        if (
            mapped_type != "courier"
            and not targets
            and not has_configured_rules
            and client is not None
            and cfg is not None
        ):
            if not cfg.logged_in or not cfg.phone_jid:
                try:
                    live_st = client.get_status()
                    cfg.connected = bool(live_st.get("connected"))
                    cfg.logged_in = bool(live_st.get("logged_in"))
                    if live_st.get("jid"):
                        cfg.phone_jid = str(live_st["jid"])
                except Exception as exc:
                    logger.debug("Nao foi possivel consultar status ao vivo do Wuzapi: %s", exc)
            if cfg.logged_in:
                owner_phone = extract_phone_from_jid(cfg.phone_jid)
                if owner_phone:
                    targets = [("WhatsApp conectado (padrão automático)", owner_phone)]

        if targets:
            sent_count, delivery_results = _send_and_record_targets(
                targets=targets,
                mapped_type=mapped_type,
                department=department,
                reference_code=reference_code,
                message=message,
                client=client,
                db=db,
                cfg=cfg,
            )
        else:
            no_target_reason = (
                "Todos os destinatários deste setor estão pausados."
                if has_configured_rules and client is not None
                else (
                    "WhatsApp da loja (Wuzapi) não conectado/pareado e nenhum destinatário ativo cadastrado."
                    if client is None or (cfg is not None and not cfg.logged_in)
                    else "Nenhum destinatário ativo cadastrado para este setor."
                )
            )
            db.add(
                NotificationDispatchLog(
                    event_type=mapped_type,
                    department=department,
                    reference_code=reference_code,
                    recipient_name="Sem destinatário configurado",
                    recipient_phone=None,
                    message=message,
                    provider="local_audit",
                    status="logged_only",
                    error_message=no_target_reason,
                )
            )
            delivery_results.append(
                {
                    "recipient": "Sem destinatário configurado",
                    "phone": None,
                    "status": "logged_only",
                    "error": no_target_reason,
                }
            )
        if commit:
            db.commit()
        else:
            db.flush()

    notif = StaffNotification(
        department=department,
        event_type=event_type,
        message=message,
        reference_code=reference_code,
        channel="wuzapi" if sent_count > 0 else "simulated_staff_whatsapp",
        dispatched_at=dispatched_at,
    )
    payload = _default_adapter.send(notif)
    payload["wuzapi_sent_count"] = sent_count
    payload["deliveries"] = delivery_results
    return payload


def enqueue_outbound_reply_outbox(
    db: Session,
    *,
    provider: str,
    recipient_phone: str,
    message: str,
    event_id: str,
    error_message: str,
) -> NotificationDispatchLog:
    """Enfileira resposta de webhook para reenvio automatico em fila persistente (outbox)."""
    row = NotificationDispatchLog(
        event_type=f"webhook_reply_{provider}",
        department="whatsapp_reply",
        reference_code=event_id[:128],
        recipient_name="Cliente WhatsApp",
        recipient_phone=recipient_phone[:32],
        message=message,
        provider=provider[:32],
        status="pending_retry",
        error_message=f"[attempt 1/5] {error_message[:250]}",
    )
    db.add(row)
    db.flush()
    return row


def _parse_attempt_count(error_message: str | None) -> int:
    match = re.match(r"^\[attempt\s+(\d+)/\d+\]\s*", error_message or "")
    return int(match.group(1)) if match else 1


def retry_pending_notifications(
    db: Session,
    *,
    settings: Settings | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    meta_transport: httpx.BaseTransport | None = None,
    evolution_transport: httpx.BaseTransport | None = None,
    max_batch: int = 25,
    max_attempts: int = 5,
    ignore_backoff: bool = False,
) -> dict[str, int]:
    """Reprocessa notificacoes pendentes no outbox com backoff exponencial."""
    cfg_settings = settings or get_settings()
    pending = list(
        db.scalars(
            select(NotificationDispatchLog)
            .where(NotificationDispatchLog.status == "pending_retry")
            .order_by(NotificationDispatchLog.id.asc())
            .limit(max_batch)
        ).all()
    )
    if not pending:
        return {"checked": 0, "sent": 0, "failed": 0, "deferred": 0}

    wuzapi_client = None
    wuzapi_loaded = False
    meta_adapter = None
    evo_adapter = None
    now_dt = datetime.now(timezone.utc)

    sent = 0
    failed = 0
    deferred = 0

    for row in pending:
        attempt = _parse_attempt_count(row.error_message)
        if not ignore_backoff and row.updated_at is not None:
            updated = (
                row.updated_at.replace(tzinfo=timezone.utc)
                if row.updated_at.tzinfo is None
                else row.updated_at.astimezone(timezone.utc)
            )
            min_wait_secs = min(600, 15 * (2 ** max(0, attempt - 1)))
            if (now_dt - updated).total_seconds() < min_wait_secs:
                deferred += 1
                continue

        if not row.recipient_phone:
            row.status = "failed"
            row.error_message = "Destinatario sem telefone configurado."
            failed += 1
            continue

        try:
            ext_id: str | None = None
            if row.provider == "meta_whatsapp":
                if meta_adapter is None:
                    from app.core.channels.whatsapp_cloud import MetaWhatsAppCloudAdapter

                    meta_adapter = MetaWhatsAppCloudAdapter(
                        settings=cfg_settings, transport=meta_transport
                    )
                res = meta_adapter.send_text_message(
                    to_recipient=row.recipient_phone, body=row.message
                )
                msgs = res.get("messages") if isinstance(res, dict) else None
                if isinstance(msgs, list) and msgs and isinstance(msgs[0], dict):
                    ext_id = str(msgs[0].get("id") or "") or None
            elif row.provider == "evolution":
                if evo_adapter is None:
                    from app.core.channels.adapters import EvolutionAPIAdapter

                    evo_adapter = EvolutionAPIAdapter(
                        settings=cfg_settings, transport=evolution_transport
                    )
                res = evo_adapter.send_text_message(
                    to_recipient=row.recipient_phone, body=row.message
                )
                if isinstance(res, dict) and res.get("key"):
                    ext_id = str(res["key"])
            else:
                if not wuzapi_loaded:
                    wuzapi_client, _cfg = build_wuzapi_client_from_db(
                        db, cfg_settings, transport=wuzapi_transport
                    )
                    wuzapi_loaded = True
                if wuzapi_client is None:
                    raise RuntimeError("Wuzapi nao configurado ou indisponivel para retry.")
                res = wuzapi_client.send_text_message(
                    phone=row.recipient_phone, body=row.message
                )
                inner = res.get("data") if isinstance(res.get("data"), dict) else res
                if isinstance(inner, dict) and inner.get("Id"):
                    ext_id = str(inner["Id"])

            row.status = "sent"
            row.external_id = ext_id
            row.error_message = None
            sent += 1
        except Exception as exc:
            next_attempt = attempt + 1
            if next_attempt >= max_attempts:
                row.status = "failed"
                row.error_message = f"[attempt {next_attempt}/{max_attempts}] {str(exc)[:240]}"
                failed += 1
            else:
                row.status = "pending_retry"
                row.error_message = f"[attempt {next_attempt}/{max_attempts}] {str(exc)[:240]}"
                deferred += 1

    db.commit()
    return {
        "checked": len(pending),
        "sent": sent,
        "failed": failed,
        "deferred": deferred,
    }
