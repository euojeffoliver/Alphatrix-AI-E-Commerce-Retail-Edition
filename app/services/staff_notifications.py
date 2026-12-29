"""Despacho de avisos estruturados para responsaveis da loja via Wuzapi WhatsApp e log auditavel.

O WhatsApp e o banco nao fecham juntos, entao "exatamente uma vez" nao existe. Aqui a escolha e nunca
repetir: a linha e marcada como duvida, com commit, ANTES do envio, e so vira "enviada" depois. Se o processo
morrer ou o banco recusar a conclusao, ela fica em "Mensagens que nao sairam" para o gestor conferir.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Protocol

import httpx
from sqlalchemy import ColumnElement, Executable, and_, delete, func, or_, select, true, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.database.base import as_utc, utc_now
from app.database.models import NotificationDispatchLog, NotificationRecipient
from app.exceptions import AlphatrixBaseError, DomainValidationError, ExternalServiceError
from app.logging_config import redact_sensitive_text
from app.services import opening_hours
from app.services.notice_pace import REPLY_DEPARTMENT, WAITING_OPENING, in_line, is_paced
from app.services.store_config_service import get_store_settings_snapshot
from app.services.whatsapp_cloud_service import build_cloud_sender, build_whatsapp_sender
from app.services.wuzapi_service import (
    _br_ninth_digit_candidate,
    normalize_whatsapp_phone,
    add_recipient,
    build_wuzapi_client_from_db,
    list_recipients,
    sync_wuzapi_session_before_send,
)

logger = logging.getLogger(__name__)

# Qual lista de contatos recebe cada tipo de aviso
_EVENT_TO_RECIPIENT_TYPE: dict[str, str] = {
    "reservation": "sales_reservation",
    "sales_reservation": "sales_reservation",
    "exchange": "exchange",
    "receiving_delivery": "delivery_manager",
    "delivery_manager": "delivery_manager",
    "human_handoff": "human_handoff",
    "courier": "courier",
    "low_stock": "delivery_manager",
}

# Resumo que cada pessoa recebe quando a loja abre (`opening_summary.py`)
OPENING_SUMMARY = "opening_summary"
# Avisos de uma entrega (`courier_delivery.py`): sempre para uma pessoa, e nunca para o setor
COURIER, COURIER_READY = "courier", "courier_ready"
COURIER_RELEASED, COURIER_CANCELLED = "courier_released", "courier_cancelled"
COURIER_EVENTS = frozenset({COURIER, COURIER_READY, COURIER_RELEASED, COURIER_CANCELLED})
# O cliente respondeu a pessoa que assumiu (`handoff_desk.py`)
HANDOFF_REPLY = "human_handoff_reply"
_TEAM_EVENTS = frozenset(_EVENT_TO_RECIPIENT_TYPE.values()) | COURIER_EVENTS | {OPENING_SUMMARY, HANDOFF_REPLY}
SECTOR_TEST = "TEST-SETOR"
# Nomes que o sistema poe sozinho quando ninguem cadastrou o responsavel
CONNECTED_PHONE, CONNECTED_DEFAULT = "WhatsApp da Loja (Conectado)", "WhatsApp conectado (padrão automático)"
_NOT_A_PERSON = frozenset({CONNECTED_PHONE, CONNECTED_DEFAULT})
TEAM_NAME = "Equipe da loja"
_ADDRESSED_RE = re.compile(r"\A\s*ATENÇÃO: [^\n]*\n")

# Aviso que ficou so no registro (WhatsApp desligado ou setor sem numero) ainda pode sair neste prazo
_LATE_DELIVERY_WINDOW = timedelta(hours=24)
# Link de acompanhamento no fim da mensagem ao cliente: vira botao na hora do envio
TRACK_LINE = "Acompanhe seu pedido: "
TRACK_BUTTON = "Acompanhar pedido"
HANDOFF_LINE = "Abra o atendimento (link só seu, não encaminhe): "
COURIER_LINE = "Confirme a saída e a entrega aqui, ou avise que não pode ir (link só seu, não encaminhe): "
STAFF_ORDER_LINE = "Atualize a situação do pedido aqui (link só seu, não encaminhe): "
CART_LINE = "Para continuar: "
CANCEL_ACCOUNT_LINE = "Se não foi você, cancele agora (não precisa de senha): "
RESERVATION_LINE = "Pague e escolha a entrega pelo site: "
ON_REQUEST_LINE = "Encomende pelo site: "
STAFF_RESERVATION_LINE = "Dê baixa quando o cliente vier buscar: "
# Final da mensagem que vira botao: a frase antes do link, o que fica no texto e o nome do botao
_BUTTONS = (
    (TRACK_LINE, "Toque no botão para acompanhar seu pedido.", TRACK_BUTTON),
    (HANDOFF_LINE, "Toque no botão para atender. O link é só seu, não encaminhe.", "Abrir atendimento"),
    (
        COURIER_LINE,
        "Toque no botão para confirmar a saída e a entrega, ou avisar que não pode ir. O link é só seu, não encaminhe.",
        "Abrir entrega",
    ),
    (STAFF_ORDER_LINE, "Toque no botão para atualizar o pedido. O link é só seu, não encaminhe.", "Atualizar pedido"),
    (CART_LINE, "Toque no botão para continuar a compra.", "Abrir carrinho"),
    (CANCEL_ACCOUNT_LINE, "Se não foi você, toque no botão para cancelar. Não precisa de senha.", "Cancelar troca"),
    (RESERVATION_LINE, "Toque no botão para informar o endereço e pagar.", "Pagar reserva"),
    (ON_REQUEST_LINE, "Toque no botão para ver o prazo e encomendar.", "Encomendar"),
    (STAFF_RESERVATION_LINE, "Quando o cliente vier buscar, toque no botão para dar baixa.", "Dar baixa"),
)
# A IA pode escrever o link da reserva no meio da frase
_RESERVATION_URL_RE = re.compile(r"(\bem )?(https://[^\s/]+/reservas/RES-[0-9]{8}-[A-Z0-9]{4,8})")
_LINK_RE = re.compile(r"(https://\S+)\s*\Z")
_BUTTON_TEXT_LIMIT = 1024
_LATE_NOTICE = "AVISO ATRASADO: confira a situacao atual no painel antes de agir.\n\n"
_SESSION_OFFLINE_CUES = ("not logged", "not connected", "no session", "disconnected")
IN_DOUBT = "Sem confirmação: a mensagem pode ter saído. Confira com quem deveria receber antes de avisar de novo."
# O intermediario desistiu de esperar, e o WhatsApp pode ter recebido
_GATEWAY_GAVE_UP = frozenset({502, 504, 520, 524})
# Banco ocupado passa rapido: esperas entre as tentativas de anotar o que ja aconteceu
_SETTLE_WAITS = (0.3, 1.5)
_SEND_ERRORS = (AlphatrixBaseError, httpx.HTTPError, OSError, ValueError, RuntimeError, SQLAlchemyError)
# Nem chegou a conectar: com certeza nada saiu
_NEVER_LEFT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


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
        # Registra apenas metadados operacionais sem expor conteudo/PII da mensagem nos logs
        logger.info(
            "Staff notification dispatched [dept=%s, event=%s, ref=%s, chars=%d]",
            notification.department,
            notification.event_type,
            notification.reference_code,
            len(notification.message or ""),
        )
        return payload


_default_adapter: StaffNotificationAdapter = SimulatedStaffWhatsAppAdapter()


def clean_line(value: str | None, fallback: str) -> str:
    """Uma linha so, sem simbolo que atrapalhe a mensagem."""
    cleaned = re.sub(r"[\r\n|#*•\[\]]+", " ", (value or "").strip())
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or fallback


def _capital(value: str) -> str:
    return value[:1].upper() + value[1:]


def format_order_notice(
    *,
    kind: str,
    customer_name: str | None,
    customer_phone: str | None = None,
    code: str,
    details: list[str],
    action: str,
    code_label: str = "Código do Pedido",
    show_phone: bool = True,
) -> str:
    """Formato unico dos avisos de pedido e entrega; o nome da loja entra no envio.

    `show_phone` fica desligado nas mensagens ao cliente, que ja sabe o proprio numero.
    """
    phone = [f"Telefone: {clean_line(customer_phone, 'Não informado')}"] if show_phone else []
    return "\n".join(
        [
            f"Pedido: {kind}",
            "",
            f"Cliente: {clean_line(customer_name, 'Não informado')}",
            *phone,
            f"{code_label}: {code}",
            "",
            *details,
            "",
            f"Ação: {action}",
        ]
    )


def items_block(items: list[str]) -> list[str]:
    """Um item fica na mesma linha; varios, um por linha."""
    clean = [clean_line(item, "") for item in items if item]
    if len(clean) <= 1:
        return [f"Itens: {clean[0] if clean else 'Conforme pedido'}"]
    return ["Itens:", *(f"- {item}" for item in clean)]


def build_stock_reservation_message(
    *,
    customer_name: str | None,
    product_name: str,
    product_sku: str,
    quantity: int,
    reservation_code: str,
    total: str,
    customer_phone: str | None = None,
    payment_method: str | None = None,
    is_pickup: bool = False,
    changed: bool = False,
    deadline: str | None = None,
    panel_link: str = "",
) -> str:
    """Reserva feita pelo atendimento, para o responsavel de vendas."""
    item = f"{quantity}x {clean_line(product_name, 'Produto')}"
    if product_sku:
        item += f" ({clean_line(product_sku, '')})"
    pays = f"Na loja ({clean_line(payment_method, 'a combinar')})" if is_pickup else "Pelo site"
    details = [f"Pagamento previsto: {pays}", *items_block([item]), f"Total: {total}"]
    if deadline:
        details.append(f"Prazo: até {deadline}. Depois disso, volta ao estoque.")
    kind = "Reserva para retirada na loja" if is_pickup else "Reserva para receber em casa"
    notice = format_order_notice(
        kind=f"{kind} (o cliente trocou)" if changed else kind,
        customer_name=customer_name,
        customer_phone=customer_phone,
        code=reservation_code,
        code_label="Código da Reserva",
        details=details,
        action=(
            "Separar o produto e receber o pagamento quando o cliente vier buscar."
            if is_pickup
            else "Aguardar o pagamento. O pedido de entrega chega em outro aviso."
        ),
    )
    return notice + panel_link


def build_checkout_pickup_message(
    *,
    order_number: str,
    customer_name: str | None,
    customer_phone: str | None,
    payment_label: str,
    items_lines: list[str],
    total: str,
    is_pickup: bool = True,
    notes: str | None = None,
) -> str:
    """Pedido da sacola que ainda sera pago, para o setor de vendas."""
    return format_order_notice(
        kind="Reserva para retirada na loja" if is_pickup else "Entrega",
        customer_name=customer_name,
        customer_phone=customer_phone,
        code=order_number,
        details=[
            f"Pagamento previsto: {clean_line(payment_label, 'A combinar')}",
            *items_block(items_lines),
            f"Total: {total}",
            f"Observações: {clean_line(notes, 'Nenhuma')}",
        ],
        action=f"Separar os itens e combinar o pagamento e a {'retirada' if is_pickup else 'entrega'} com o cliente.",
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
    """Troca pedida no atendimento, no mesmo formato dos avisos de pedido."""
    return format_order_notice(
        kind="Troca de produto",
        customer_name=customer_name,
        customer_phone=customer_phone,
        code=protocol,
        code_label="Protocolo da Troca",
        details=[
            f"Código do Pedido: {clean_line(order_number, 'Não informado')}",
            f"Produto: {clean_line(product_label, 'Não informado')}",
            f"Motivo: {_capital(clean_line(defect_description, 'Não informado'))}",
            f"Pagamento: {clean_line(payment_method, 'Não informado')}",
            f"Visita à loja: {_capital(clean_line(preferred_schedule, 'A combinar'))}",
            f"Foto do produto: {'Enviada na conversa' if has_photo else 'Não enviada'}",
        ],
        action="Conferir o produto, a embalagem original e a nota fiscal, e avaliar se é defeito de fábrica ou mau uso.",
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
    company = clean_line(company_name, "Fornecedor")
    driver = clean_line(driver_name, "Não informado")
    qty = clean_line(item_quantity, "A conferir no recebimento")
    return "\n".join(
        [
            "AGENDAMENTO DE RECEBIMENTO",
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
    summary: str | None = None,
    by_link: bool = False,
) -> str:
    """Aviso para o celular pessoal do colaborador: sem o telefone do cliente, que fica na loja."""
    who = clean_line(customer_name, "nome não informado")
    channel_txt = clean_line(channel_label, "Atendimento Digital")
    reason_txt = clean_line(reason, "Solicitou atendimento humano")
    summary_txt = clean_line(summary or last_message, "O cliente pediu uma pessoa")
    digits = re.sub(r"\D", "", customer_phone or "")
    where = (
        f"Responda pelo celular da loja, na conversa com o número de final {digits[-4:]}"
        if channel_txt == "WhatsApp" and len(digits) >= 4
        else "Abra o atendimento no painel da loja, em Central de Solicitações"
    )
    return "\n".join(
        [
            "ATENDIMENTO HUMANO",
            f"Chamado: {handoff_id}",
            f"Cliente: {who}",
            f"Canal: {channel_txt}",
            f"Motivo: {reason_txt}",
            f"Resumo: {summary_txt}",
            *([] if by_link else [where]),
        ]
    )


def extract_phone_from_jid(phone_jid: str | None) -> str | None:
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
                recipient_name=CONNECTED_PHONE,
                whatsapp_phone=phone,
            )
            created.append(ev_type)

    return {
        "phone": phone,
        "created_event_types": created,
        "items": list_recipients(db),
    }


def settle(db: Session, *statements: Executable) -> bool:
    """Grava a conclusao de algo que ja aconteceu la fora, insistindo se o banco estiver ocupado."""
    for wait in (*_SETTLE_WAITS, None):
        try:
            for statement in statements:
                db.execute(statement)
            db.commit()
            return True
        except SQLAlchemyError as exc:
            db.rollback()
            if wait is None:
                logger.error("Envio sem conclusao gravada (%s)", type(exc).__name__)
                return False
            time.sleep(wait)
    return False


def _may_have_left(exc: Exception) -> bool:
    """A falha veio depois de a mensagem partir, ou nao da para saber: repetir pode duplicar."""
    if not isinstance(exc, _SEND_ERRORS):
        return True
    cause = exc if isinstance(exc, (httpx.HTTPError, ValueError)) else exc.__cause__
    if isinstance(cause, httpx.RequestError):
        return not isinstance(cause, _NEVER_LEFT)
    code = (getattr(exc, "details", None) or {}).get("status_code")
    if code is None and (found := re.search(r"\bHTTP (\d{3})\b", str(exc))):
        code = int(found[1])
    return code in _GATEWAY_GAVE_UP or isinstance(cause, json.JSONDecodeError)


def _send_marked(
    db: Session, row: NotificationDispatchLog, send: Callable[[], Any], *, keep_sent: bool = True
) -> tuple[str, str | None]:
    """Envia o que ja esta marcado como duvida, com commit. Devolve `sent`, `doubt` ou `error`, com o motivo."""
    mine = NotificationDispatchLog.id == row.id
    try:
        response = send()
    except Exception as exc:
        # Erro desconhecido tambem e duvida: a marca ja esta gravada e a fila segue para o proximo
        reason = redact_sensitive_text(str(exc))[:240]
        return ("doubt", reason) if _may_have_left(exc) else ("error", reason)
    if not keep_sent:
        settle(db, delete(NotificationDispatchLog).where(mine))
        return "sent", None
    response = response if isinstance(response, dict) else {}
    data = response["data"] if isinstance(response.get("data"), dict) else response
    external_id = data.get("Id") or response.get("key")
    settle(
        db,
        update(NotificationDispatchLog)
        .where(mine)
        .values(status="sent", external_id=str(external_id) if external_id else None, error_message=None),
    )
    return "sent", None


def _send_once(
    db: Session, row: NotificationDispatchLog, send: Callable[[str, str], dict[str, Any]]
) -> tuple[str, str | None]:
    """Tira da fila de reenvio, marca e envia. `skipped` = nada saiu agora e a linha continua como estava."""
    marked = (
        update(NotificationDispatchLog)
        .where(NotificationDispatchLog.id == row.id, NotificationDispatchLog.status == "pending_retry")
        .values(status="failed", error_message=IN_DOUBT)
    )
    try:
        mine = db.execute(marked).rowcount == 1
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        return "skipped", None
    if not mine:
        return "skipped", None
    return _send_marked(db, row, lambda: send(row.recipient_phone or "", row.message))


def mark_reply(
    db: Session, *, provider: str, recipient_phone: str, message: str, event_id: str
) -> NotificationDispatchLog:
    """Marca que a resposta VAI sair. Nao faz commit: vale junto com a saida da fila de quem chama."""
    row = enqueue_outbound_reply_outbox(
        db, provider=provider, recipient_phone=recipient_phone, message=message, event_id=event_id, error_message=""
    )
    row.status, row.error_message = "failed", IN_DOUBT
    db.flush()
    return row


def send_reply_once(db: Session, reply: NotificationDispatchLog, send: Callable[[str], Any]) -> str:
    """Envia uma vez a resposta de `mark_reply`, ja com o commit de quem chama feito.

    `sent`: saiu, e a marca e apagada. `error`: nao saiu, e a fila de reenvio cuida. `doubt`: pode ter saido,
    nao repete e aparece em "Mensagens que nao sairam". Nao levanta erro por causa do envio.
    """
    provider, phone, body = reply.provider, reply.recipient_phone, reply.message
    outcome, reason = _send_marked(db, reply, lambda: send(body), keep_sent=False)
    if outcome == "sent":
        return outcome
    if outcome == "error":
        _back_to_retry(db, reply.id, f"[attempt 1/5] {reason}")
    logger.warning("Falha ao enviar resposta via %s para %s: %s", provider, _masked(phone), reason)
    return outcome


def _back_to_retry(db: Session, row_id: int, error: str) -> None:
    settle(
        db,
        update(NotificationDispatchLog)
        .where(NotificationDispatchLog.id == row_id)
        .values(status="pending_retry", error_message=error),
    )


def _masked(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return f"***-{digits[-4:]}" if len(digits) >= 4 else "****"


def record_targets(
    db: Session,
    *,
    targets: list[tuple[str, str]],
    mapped_type: str,
    department: str,
    reference_code: str | None,
    message: str,
    client: Any,
    personal: dict[str, str] | None = None,
    to_team: bool = True,
) -> list[dict[str, Any]]:
    """Uma linha por pessoa, ainda sem enviar. `log_id` diz a `send_recorded` o que falta sair.

    `to_team` coloca o nome de quem recebe; a mensagem ao cliente nao leva.
    """
    error = None if client is not None else "WhatsApp da loja não conectado/configurado no painel /admin."
    rows = [
        NotificationDispatchLog(
            event_type=mapped_type,
            department=department,
            reference_code=reference_code,
            recipient_name=name,
            recipient_phone=phone,
            message=(addressed_to(message, name) if to_team else message) + (personal or {}).get(phone, ""),
            provider="local_audit" if client is None else getattr(client, "provider", "wuzapi"),
            status="logged_only" if client is None else "pending_retry",
            error_message=error,
        )
        for name, phone in targets
    ]
    db.add_all(rows)
    db.flush()
    return [
        {"recipient": row.recipient_name, "phone": row.recipient_phone, "status": row.status, "error": error}
        | ({"log_id": row.id} if client is not None else {})
        for row in rows
    ]


def split_link_button(message: str) -> tuple[str, str, str] | None:
    """Texto sem o link, o link e o nome do botao, quando a mensagem termina com um link que vira botao.

    O registro guarda a mensagem inteira. So https: o endereco local da loja nao abre no celular do cliente.
    """
    if (found := _LINK_RE.search(message)) is not None:
        before = message[: found.start()]
        for line, instead, label in _BUTTONS:
            if before.endswith(line):
                text = before.removesuffix(line) + instead
                return (text, found[1], label) if len(text) <= _BUTTON_TEXT_LIMIT else None
    links = {link for _em, link in _RESERVATION_URL_RE.findall(message)}
    if len(links) == 1:
        text = _RESERVATION_URL_RE.sub(lambda m: "no botão abaixo" if m[1] else "o botão abaixo", message)
        return (text, links.pop(), "Abrir reserva") if len(text) <= _BUTTON_TEXT_LIMIT else None
    return None


def staff_reservation_link(db: Session, settings: Settings, code: str) -> str:
    """Final do aviso de retirada: abre a baixa no painel, que pede o login de sempre. Vazio sem endereco publico."""
    from app.services.public_address_service import public_base_url

    base_url = public_base_url(db, settings)
    return f"\n\n{STAFF_RESERVATION_LINE}{base_url}/admin?tab=orders&retirada={code}" if base_url else ""


def send_message(client: Any, phone: str, body: str, *, own_phone: str | None = None) -> dict[str, Any]:
    """Envia com botao quando ha link de acompanhamento. Botao recusado vira o texto de sempre, com o link."""
    parts = split_link_button(body)
    # O WhatsApp nao mostra botao na conversa da loja com ela mesma
    to_itself = own_phone and normalize_whatsapp_phone(phone) in {own_phone, _br_ninth_digit_candidate(own_phone)}
    if parts and not to_itself:
        try:
            sent = client.send_link_button(phone=phone, body=parts[0], label=parts[2], url=parts[1])
            if sent is not None:
                return sent
        except ExternalServiceError as exc:
            reason = str(exc).lower()
            if _may_have_left(exc) or any(cue in reason for cue in (*_SESSION_OFFLINE_CUES, "timed out", "timeout")):
                raise
            logger.warning("Botao recusado, enviando o link no texto (%s)", type(exc).__name__)
    return client.send_text_message(phone=phone, body=body)


def _wuzapi_with_reconnect(db: Session, client: Any, cfg: Any) -> Callable[[str, str], dict[str, Any]]:
    """Envio pelo QR Code que, na primeira resposta de sessao desligada, reconecta e tenta mais uma vez."""
    synced_once = False

    def send(phone: str, body: str) -> dict[str, Any]:
        nonlocal synced_once
        own_phone = extract_phone_from_jid(cfg.phone_jid if cfg is not None else None)
        try:
            response = send_message(client, phone, body, own_phone=own_phone)
        except _SEND_ERRORS as exc:
            offline = any(cue in str(exc).lower() for cue in _SESSION_OFFLINE_CUES)
            if synced_once or not offline:
                raise
            synced_once = True
            if not sync_wuzapi_session_before_send(db, client, cfg):
                raise
            response = send_message(client, phone, body, own_phone=own_phone)
        if cfg is not None and not cfg.logged_in:
            cfg.connected = True
            cfg.logged_in = True
        return response

    return send


def send_recorded(db: Session, settings: Settings, result: dict[str, Any], *, client: Any, cfg: Any) -> None:
    """Envia o que ja esta gravado com commit e atualiza `result`, que veio de um aviso com `commit=False`.

    Com o intervalo ligado nada sai aqui: a mensagem fica na fila, e `notice_sender` envia na vez dela.
    """
    if is_paced(settings):
        for delivery in result.get("deliveries", [result]):
            if delivery.pop("log_id", None):
                delivery["status"] = "queued"
        return
    provider = getattr(client, "provider", "wuzapi")

    def plain(phone: str, body: str) -> dict[str, Any]:
        return send_message(client, phone, body)

    send = _wuzapi_with_reconnect(db, client, cfg) if provider == "wuzapi" else plain

    sent_count = 0
    for delivery in result.get("deliveries", [result]):
        log_id = delivery.pop("log_id", None)
        row = db.get(NotificationDispatchLog, log_id) if log_id and client is not None else None
        if row is None:
            continue
        outcome, reason = _send_once(db, row, send)
        if outcome == "skipped":
            continue
        delivery["status"] = {"sent": "sent", "doubt": "failed", "error": "pending_retry"}[outcome]
        if outcome == "sent":
            sent_count += 1
            continue
        delivery["error"] = f"[attempt 1/5] {reason}" if outcome == "error" else IN_DOUBT
        if outcome == "error":
            _back_to_retry(db, row.id, delivery["error"])
        logger.warning(
            "Falha ao enviar WhatsApp [event=%s, ref=%s, dest=%s]: %s",
            row.event_type,
            row.reference_code,
            _masked(row.recipient_phone),
            reason,
        )
    if "deliveries" in result:
        result["wuzapi_sent_count"] = sent_count
        if sent_count:
            result["channel"] = provider


def with_store_header(db: Session, message: str, *, settings: Settings | None = None) -> str:
    """Coloca o nome da empresa no topo: quem recebe precisa saber de que loja e a mensagem."""
    store_name = str(get_store_settings_snapshot(db, settings=settings).get("store_name") or "").strip()
    return f"{clean_line(store_name, 'Loja').upper()}\n{message}"


def with_company_header(db: Session, message: str, *, settings: Settings | None = None) -> str:
    """Cabecalho dos avisos: nome da loja e razao social."""
    store = get_store_settings_snapshot(db, settings=settings)
    name = clean_line(str(store.get("store_name") or ""), "Loja")
    legal = clean_line(str(store.get("legal_name") or ""), "")
    # Sem razao social informada, o cadastro guarda um nome automatico, que nao e o da empresa
    automatic = {name.lower(), f"{name} ai commerce".lower(), f"{name} commerce".lower()}
    header = name.upper()
    if legal and legal.lower() not in automatic:
        header += f" - {legal}"
    return f"{header}\n{message}"


def addressed_to(message: str, name: str | None, *, late: bool = False) -> str:
    """Poe o responsavel cadastrado logo abaixo do cabecalho da empresa. Chamar de novo troca o nome, sem repetir."""
    person = clean_line(name, TEAM_NAME)
    if person in _NOT_A_PERSON:
        person = TEAM_NAME
    header, _, body = message.partition("\n")
    body = _ADDRESSED_RE.sub("", body).lstrip()
    return f"{header}\n\nATENÇÃO: {person}\n\n{_LATE_NOTICE if late else ''}{body}"


def notify_customer(
    db: Session,
    settings: Settings,
    *,
    phone: str,
    name: str | None,
    event_type: str,
    reference_code: str,
    message: str,
    marketing: bool = False,
    wuzapi_transport: httpx.BaseTransport | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Avisa o cliente pelo WhatsApp da loja; se o envio falhar, fica na fila de reenvio.

    `marketing` nao sai pela API oficial: a Meta exige um modelo aprovado so para propaganda.
    `commit=False` so grava: quem chamou faz o commit e depois chama `send_recorded`.
    """
    client, cfg = build_whatsapp_sender(
        db, settings, transport=wuzapi_transport, allow_cloud=not marketing
    )
    message = with_company_header(db, message, settings=settings)
    [result] = record_targets(
        db,
        targets=[((name or "").strip()[:120] or "Cliente", phone[:32])],
        mapped_type=event_type,
        department="cliente",
        reference_code=reference_code,
        message=message,
        client=client,
        to_team=False,
    )
    if commit:
        db.commit()
        send_recorded(db, settings, result, client=client, cfg=cfg)
    return result


def may_leave_now(db: Session, settings: Settings) -> ColumnElement[bool]:
    """Com a loja fechada, so o que nao e para a equipe. O teste de setor sai: alguem pediu agora no painel."""
    log = NotificationDispatchLog
    if opening_hours.team_is_working(db, settings):
        return true()
    return or_(log.event_type.not_in(_TEAM_EVENTS), func.coalesce(log.reference_code, "") == SECTOR_TEST)


def resolve_staff_targets(
    db: Session, mapped_type: str, *, client: Any, cfg: Any
) -> tuple[list[tuple[str, str]], bool]:
    """Numeros ativos do setor e se ele ja teve algum cadastrado (mesmo que pausado)."""
    rows = db.scalars(
        select(NotificationRecipient).where(NotificationRecipient.event_type == mapped_type)
    ).all()
    targets = [(row.recipient_name, row.whatsapp_phone) for row in rows if row.is_active]
    # Sem ninguem cadastrado, o aviso vai ao proprio WhatsApp da loja para nao se perder em
    # silencio (exceto entregadores)
    if mapped_type == "courier" or rows or client is None or cfg is None:
        return targets, bool(rows)
    # Pela API oficial o numero da loja nao consegue escrever para ele mesmo
    if getattr(client, "provider", "wuzapi") == "meta_whatsapp":
        return targets, False
    if not cfg.logged_in or not cfg.phone_jid:
        try:
            live_st = client.get_status()
            cfg.connected = bool(live_st.get("connected"))
            cfg.logged_in = bool(live_st.get("logged_in"))
            if live_st.get("jid"):
                cfg.phone_jid = str(live_st["jid"])
        except (AlphatrixBaseError, httpx.HTTPError, OSError, ValueError) as exc:
            logger.debug(
                "Nao foi possivel consultar status ao vivo do Wuzapi (%s)", type(exc).__name__
            )
    owner_phone = extract_phone_from_jid(cfg.phone_jid) if cfg.logged_in else None
    if owner_phone:
        targets = [(CONNECTED_DEFAULT, owner_phone)]
    return targets, False


def _hold_until_opening(
    db: Session, *, only: NotificationRecipient | None, message: str, **log: Any
) -> list[dict[str, Any]]:
    db.add(
        NotificationDispatchLog(
            **log,
            recipient_name=only.recipient_name if only else "Equipe",
            recipient_phone=only.whatsapp_phone if only else None,
            message=message,
            provider=WAITING_OPENING,
            status="pending_retry",
        )
    )
    return [{"recipient": "Equipe", "phone": None, "status": "queued", "error": None}]


def _record_no_target(
    db: Session, *, client: Any, cfg: Any, has_rules: bool, message: str, **log: Any
) -> list[dict[str, Any]]:
    """Ninguem para receber: fica no historico do painel, com o motivo."""
    if has_rules and client is not None:
        reason = "Todos os destinatários deste setor estão pausados."
    elif client is None or (cfg is not None and not cfg.logged_in):
        reason = "WhatsApp da loja não conectado e nenhum destinatário ativo cadastrado."
    else:
        reason = "Nenhum destinatário ativo cadastrado para este setor."
    name = "Sem destinatário configurado"
    db.add(
        NotificationDispatchLog(
            **log,
            recipient_name=name,
            recipient_phone=None,
            message=message,
            provider="local_audit",
            status="logged_only",
            error_message=reason,
        )
    )
    return [{"recipient": name, "phone": None, "status": "logged_only", "error": reason}]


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
    personal: dict[str, str] | None = None,
    brief: str | None = None,
    only: NotificationRecipient | None = None,
) -> dict[str, Any]:
    """Avisa no WhatsApp quem cuida do assunto e registra o envio.

    Com a loja fechada nada sai: o aviso espera a abertura e entra no resumo de cada pessoa, com o texto
    curto de `brief` quando houver.
    `personal`: final da mensagem de cada pessoa, por telefone. So quem esta cadastrado recebe o seu.
    `only`: manda para esta pessoa, e nao para o setor inteiro.
    `commit=False` so grava: quem chamou faz o commit e depois chama `send_recorded`.
    """
    dispatched_at = datetime.now(timezone.utc).isoformat()

    def notice(text: str, channel: str) -> StaffNotification:
        return StaffNotification(
            department=department,
            event_type=event_type,
            message=text,
            reference_code=reference_code,
            channel=channel,
            dispatched_at=dispatched_at,
        )

    if adapter is not None:
        return adapter.send(notice(message, adapter.adapter_name))

    cfg_settings = settings or get_settings()
    mapped_type = _EVENT_TO_RECIPIENT_TYPE.get(event_type, event_type)
    log = {"event_type": mapped_type, "department": department, "reference_code": reference_code}
    results: list[dict[str, Any]] = []
    client: Any = None
    cfg: Any = None
    waits = db is not None and reference_code != SECTOR_TEST and not opening_hours.team_is_working(db, cfg_settings)
    if waits:
        results = _hold_until_opening(db, only=only, message=brief or message, **log)
    elif db is not None:
        message = with_company_header(db, message, settings=cfg_settings)
        client, cfg = build_whatsapp_sender(db, cfg_settings, transport=wuzapi_transport)
        if only is not None:
            targets, has_rules = [(only.recipient_name, only.whatsapp_phone)], True
        else:
            targets, has_rules = resolve_staff_targets(db, mapped_type, client=client, cfg=cfg)
        if targets:
            results = record_targets(
                db,
                targets=targets,
                mapped_type=mapped_type,
                department=department,
                reference_code=reference_code,
                message=message,
                client=client,
                personal=personal,
            )
        else:
            results = _record_no_target(db, client=client, cfg=cfg, has_rules=has_rules, message=message, **log)
    if db is not None:
        db.commit() if commit else db.flush()

    notif = notice(message, "simulated_staff_whatsapp")
    if waits:
        logger.info("Aviso da equipe espera a loja abrir [event=%s, ref=%s]", event_type, reference_code)
        payload = notif.to_dict()
    else:
        payload = _default_adapter.send(notif)
    payload["wuzapi_sent_count"] = 0
    payload["deliveries"] = results
    if db is not None and commit:
        send_recorded(db, cfg_settings, payload, client=client, cfg=cfg)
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
        department=REPLY_DEPARTMENT,
        reference_code=event_id[:80],
        recipient_name="Cliente WhatsApp",
        recipient_phone=recipient_phone[:160],
        message=message,
        provider=provider[:32],
        status="pending_retry",
        error_message=f"[attempt 1/5] {error_message[:250]}",
    )
    db.add(row)
    db.flush()
    return row


def record_failed_deliveries(db: Session, failures: list[tuple[str, str]]) -> None:
    """A Meta aceita o envio e so depois avisa que nao entregou: corrige o historico do painel."""
    for external_id, reason in failures:
        row = db.scalar(
            select(NotificationDispatchLog).where(
                NotificationDispatchLog.external_id == external_id[:128],
                NotificationDispatchLog.provider == "meta_whatsapp",
            )
        )
        if row is not None:
            row.status = "failed"
            row.error_message = redact_sensitive_text(reason)[:300]
    if failures:
        db.commit()


def _parse_attempt_count(error_message: str | None) -> int:
    match = re.match(r"^\[attempt\s+(\d+)/\d+\]\s*", error_message or "")
    return int(match.group(1)) if match else 1


def never_went_out() -> ColumnElement[bool]:
    """O que "Mensagens que nao sairam" mostra, com o aviso que so ficou no registro e ja passou do prazo."""
    log = NotificationDispatchLog
    expired = and_(
        log.status == "logged_only",
        log.provider == "local_audit",
        log.created_at < utc_now() - _LATE_DELIVERY_WINDOW,
        func.coalesce(log.reference_code, "") != SECTOR_TEST,
    )
    # Sem erro anotado, o aviso so esta esperando a vez na fila
    trying_again = and_(log.status == "pending_retry", log.error_message.is_not(None))
    return or_(log.status == "failed", trying_again, expired)


def _requeue_undelivered_alerts(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None
) -> None:
    """Poe na fila o que ficou so no registro, assim que houver WhatsApp conectado e destinatario."""
    rows = db.scalars(
        select(NotificationDispatchLog)
        .where(
            NotificationDispatchLog.status == "logged_only",
            NotificationDispatchLog.provider == "local_audit",
            NotificationDispatchLog.created_at >= utc_now() - _LATE_DELIVERY_WINDOW,
            may_leave_now(db, settings),
        )
        .order_by(NotificationDispatchLog.id)
        .limit(50)
    ).all()
    if not rows:
        return
    client, cfg = build_whatsapp_sender(db, settings, transport=wuzapi_transport)
    if client is None or cfg is None or not cfg.logged_in:
        return
    provider = getattr(client, "provider", "wuzapi")
    staff_types = set(_EVENT_TO_RECIPIENT_TYPE.values())
    for row in rows:
        if row.reference_code == SECTOR_TEST:
            continue
        if row.recipient_phone:
            targets = [(row.recipient_name, row.recipient_phone)]
        elif row.event_type in staff_types:
            targets, _has_rules = resolve_staff_targets(
                db, row.event_type, client=client, cfg=cfg
            )
        else:
            continue
        if not targets:
            continue
        texts = [
            addressed_to(row.message, name, late=True) if row.event_type in staff_types else row.message
            for name, _phone in targets
        ]
        # O proprio registro vira o primeiro envio, e so um processo consegue pega-lo
        (first_name, first_phone), *others = targets
        taken = db.execute(
            update(NotificationDispatchLog)
            .where(NotificationDispatchLog.id == row.id, NotificationDispatchLog.status == "logged_only")
            .values(
                recipient_name=first_name,
                recipient_phone=first_phone,
                message=texts[0],
                provider=provider,
                status="pending_retry",
                error_message=None,
            )
        )
        if taken.rowcount == 1:
            db.add_all(
                NotificationDispatchLog(
                    event_type=row.event_type,
                    department=row.department,
                    reference_code=row.reference_code,
                    recipient_name=name,
                    recipient_phone=phone,
                    message=text,
                    provider=provider,
                    status="pending_retry",
                )
                for (name, phone), text in zip(others, texts[1:], strict=True)
            )
        db.commit()


def channel_senders(
    db: Session,
    settings: Settings,
    *,
    wuzapi_transport: httpx.BaseTransport | None = None,
    meta_transport: httpx.BaseTransport | None = None,
    evolution_transport: httpx.BaseTransport | None = None,
) -> Callable[[str, str, str], dict[str, Any]]:
    """Envio por canal gravado na linha. Cada canal e montado uma vez, so se for usado."""
    senders: dict[str, Callable[[str, str], dict[str, Any]]] = {}

    def send_as(provider: str, phone: str, body: str) -> dict[str, Any]:
        if provider not in senders:
            if provider == "meta_whatsapp":
                meta = build_cloud_sender(db, settings, transport=meta_transport or wuzapi_transport)
                senders[provider] = lambda to, text: send_message(meta, to, text)
            elif provider == "evolution":
                from app.core.channels.adapters import EvolutionAPIAdapter

                evolution = EvolutionAPIAdapter(settings=settings, transport=evolution_transport)
                senders[provider] = lambda to, text: evolution.send_text_message(to_recipient=to, body=text)
            else:
                wuzapi, cfg = build_wuzapi_client_from_db(db, settings, transport=wuzapi_transport)
                if wuzapi is None:
                    raise RuntimeError("Wuzapi nao configurado ou indisponivel para retry.")
                senders[provider] = _wuzapi_with_reconnect(db, wuzapi, cfg)
        return senders[provider](phone, body)

    return send_as


def is_due(row: NotificationDispatchLog, now: datetime) -> bool:
    """A primeira tentativa sai logo; depois de uma falha, espera 15 s, 30 s, 1 min, ate 10 min."""
    if row.error_message is None or row.updated_at is None:
        return True
    wait = min(600, 15 * (2 ** max(0, _parse_attempt_count(row.error_message) - 1)))
    return (now - as_utc(row.updated_at)).total_seconds() >= wait


def resend(
    db: Session, row: NotificationDispatchLog, send_as: Callable[[str, str, str], dict[str, Any]], *, max_attempts: int = 5
) -> str:
    """Envia uma linha da fila e grava o resultado: `sent`, `failed` ou `deferred` (tenta de novo depois)."""
    if not row.recipient_phone:
        row.status = "failed"
        row.error_message = "Destinatario sem telefone configurado."
        db.commit()
        return "failed"
    attempt = _parse_attempt_count(row.error_message)
    outcome, reason = _send_once(db, row, partial(send_as, row.provider))
    if outcome != "error":
        return {"sent": "sent", "skipped": "deferred", "doubt": "failed"}[outcome]
    # WhatsApp desconectado nao gasta tentativa: a loja pode levar horas para parear de novo
    offline = any(cue in (reason or "").lower() for cue in _SESSION_OFFLINE_CUES)
    keep_waiting = offline and datetime.now(timezone.utc) - as_utc(row.created_at) < _LATE_DELIVERY_WINDOW
    next_attempt = attempt if keep_waiting else attempt + 1
    gave_up = next_attempt >= max_attempts
    settle(
        db,
        update(NotificationDispatchLog)
        .where(NotificationDispatchLog.id == row.id)
        .values(
            status="failed" if gave_up else "pending_retry",
            error_message=f"[attempt {next_attempt}/{max_attempts}] {reason}",
        ),
    )
    return "failed" if gave_up else "deferred"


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
    """Reenvia o que falhou, com espera crescente. Com o intervalo ligado, aqui so saem respostas de conversa."""
    cfg_settings = settings or get_settings()
    _requeue_undelivered_alerts(db, cfg_settings, wuzapi_transport=wuzapi_transport)
    waiting = and_(
        NotificationDispatchLog.status == "pending_retry",
        NotificationDispatchLog.provider != WAITING_OPENING,
        may_leave_now(db, cfg_settings),
    )
    queued = 0
    if is_paced(cfg_settings):
        waiting = and_(waiting, NotificationDispatchLog.department == REPLY_DEPARTMENT)
        if ignore_backoff:
            # Pedido pelo painel: volta para a fila como novo e sai na vez dele
            db.execute(update(NotificationDispatchLog).where(in_line()).values(error_message=None))
            db.commit()
        queued = db.scalar(select(func.count()).select_from(NotificationDispatchLog).where(in_line())) or 0
    pending = list(
        db.scalars(
            select(NotificationDispatchLog).where(waiting).order_by(NotificationDispatchLog.id.asc()).limit(max_batch)
        ).all()
    )
    send_as = channel_senders(
        db,
        cfg_settings,
        wuzapi_transport=wuzapi_transport,
        meta_transport=meta_transport,
        evolution_transport=evolution_transport,
    )
    now = datetime.now(timezone.utc)
    done = {"sent": 0, "failed": 0, "deferred": 0}
    for row in pending:
        ready = ignore_backoff or is_due(row, now)
        done[resend(db, row, send_as, max_attempts=max_attempts) if ready else "deferred"] += 1
    db.commit()
    return {"checked": len(pending), **done, "queued": queued}
