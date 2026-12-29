"""Resumo da abertura: com a loja fechada, os avisos da equipe esperam e viram uma mensagem por pessoa.

Quem recebe e o que ainda vale sao vistos so na abertura: pedido cancelado de madrugada nao manda ninguem separar.
"""

from __future__ import annotations

from collections import Counter

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import as_utc, utc_now
from app.database.models import HumanHandoff, NotificationDispatchLog, Order, Reservation
from app.services import courier_delivery, opening_hours
from app.services.handoff_desk import personal_links as personal_handoff_links
from app.services.notice_pace import waiting_for_opening
from app.services.order_messages import COURIER_COMES_LATER
from app.services.staff_notifications import (
    COURIER,
    COURIER_CANCELLED,
    COURIER_EVENTS,
    COURIER_READY,
    COURIER_RELEASED,
    HANDOFF_REPLY,
    OPENING_SUMMARY,
    record_targets,
    resolve_staff_targets,
    with_company_header,
)
from app.services.staff_order_link import personal_links
from app.services.whatsapp_cloud_service import build_whatsapp_sender
from app.timezone_utils import to_brasilia

SALE = ("venda", "vendas")
_NAMES = {
    "exchange": ("troca", "trocas"),
    "delivery_manager": ("aviso de recebimento ou estoque", "avisos de recebimento ou estoque"),
    "human_handoff": ("cliente esperando atendente", "clientes esperando atendente"),
    HANDOFF_REPLY: ("cliente respondeu", "clientes responderam"),
    COURIER: ("entrega", "entregas"),
    COURIER_READY: ("pedido pronto para buscar", "pedidos prontos para buscar"),
    COURIER_CANCELLED: ("entrega cancelada", "entregas canceladas"),
    COURIER_RELEASED: ("entrega passada para outra pessoa", "entregas passadas para outra pessoa"),
}
_OTHER = ("aviso", "avisos")
# A API oficial aceita ate 4096 letras por mensagem
_MAX_CHARS = 3500
_SOLVED = "Não precisou sair: já estava resolvido quando a loja abriu."


class _Notice:
    """Um aviso guardado, com o que ele e agora."""

    def __init__(self, db: Session, settings: Settings, row: NotificationDispatchLog) -> None:
        self.row = row
        self.links: dict[str, str] = {}
        # Quem ja estava escolhido quando o aviso foi guardado. Vazio, vai para o setor
        self.only = (row.recipient_name, row.recipient_phone) if row.recipient_phone else None
        self.note = ""
        self.names = _NAMES.get(row.event_type, _OTHER)
        self.outdated: str | None = None
        code = row.reference_code or ""
        order = None
        if row.event_type in {"sales_reservation", COURIER, COURIER_READY}:
            order = db.scalar(select(Order).where(Order.order_number == code))
        if order is not None:
            is_sale = row.message.startswith("Código do Pedido:")
            if is_sale:
                self.names, self.links = SALE, personal_links(db, settings, order)
                waits = order.status == "confirmed" and courier_delivery.needs_courier(order)
                self.note = COURIER_COMES_LATER if waits and courier_delivery.active_couriers(db) else ""
            over = order.status in {"cancelled", "delivered"} or order.payment_status == "refunded"
            # Pagamento para revisar continua valendo depois do cancelamento
            if over and (is_sale or row.event_type in COURIER_EVENTS):
                self.outdated = _SOLVED
            elif row.event_type in COURIER_EVENTS:
                self._check_courier(db, settings, order)
        elif row.event_type == "sales_reservation":
            reservation = db.scalar(select(Reservation).where(Reservation.reservation_code == code))
            if reservation is not None:
                self.names = ("reserva", "reservas")
                expired = reservation.expires_at is not None and as_utc(reservation.expires_at) <= utc_now()
                self.outdated = _SOLVED if reservation.status != "active" or expired else None
        elif row.event_type in {"human_handoff", HANDOFF_REPLY} and code.removeprefix("ATD-").isdigit():
            handoff = db.get(HumanHandoff, int(code.removeprefix("ATD-")))
            still = {"pending"} if row.event_type == "human_handoff" else {"pending", "in_progress"}
            self.outdated = _SOLVED if handoff is not None and handoff.status not in still else None
            self.links = personal_handoff_links(db, settings, int(code.removeprefix("ATD-")))

    def _check_courier(self, db: Session, settings: Settings, order: Order) -> None:
        person = courier_delivery.holder(db, order)
        if person is None or person.whatsapp_phone != self.row.recipient_phone:
            self.outdated = "Não precisou sair: a entrega mudou antes de a loja abrir."
        elif self.row.event_type == COURIER:
            self.links = courier_delivery.personal_link(db, settings, order, person)

    def text(self, phone: str) -> str:
        when = to_brasilia(self.row.created_at)
        title = self.names[0].capitalize()
        return f"{title} em {when:%d/%m às %H:%M}\n{self.row.message}{self.note}{self.links.get(phone, '')}"


def _summaries(notices: list[_Notice], phone: str) -> list[str]:
    """O texto de uma pessoa. So se divide quando nao cabe em uma mensagem, para nao perder nenhum aviso."""
    counted = Counter(notice.names for notice in notices)
    total = ", ".join(f"{count} {names[count > 1]}" for names, count in counted.items())
    head = f"Enquanto a loja estava fechada: {total}."
    # O entregador nao usa o painel: o link de cada entrega ja vem no texto dela
    only_deliveries = all(notice.row.event_type in COURIER_EVENTS for notice in notices)
    tail = "" if only_deliveries else "\n\nAção: Confira no painel e dê andamento."
    parts: list[str] = []
    for number, notice in enumerate(notices, start=1):
        block = f"\n\n{number}. {notice.text(phone)}"
        if parts and len(parts[-1]) + len(block) + len(tail) <= _MAX_CHARS:
            parts[-1] += block
        else:
            parts.append((head if not parts else "Continuação do resumo.") + block)
    parts[-1] += tail
    return parts


def send_opening_summaries(
    db: Session, settings: Settings, *, wuzapi_transport: httpx.BaseTransport | None = None
) -> int:
    """Com a loja aberta, troca os avisos guardados por um resumo para cada pessoa. Devolve quantas mensagens gravou.

    So grava: quem envia e a fila, no intervalo e com as novas tentativas de sempre.
    """
    if not opening_hours.team_is_working(db, settings):
        return 0
    rows = db.scalars(
        select(NotificationDispatchLog).where(waiting_for_opening()).order_by(NotificationDispatchLog.id)
    ).all()
    if not rows:
        return 0
    notices = [_Notice(db, settings, row) for row in rows]
    client, cfg = build_whatsapp_sender(db, settings, transport=wuzapi_transport)
    people: dict[str, tuple[str, list[_Notice]]] = {}
    targets: dict[str, list[tuple[str, str]]] = {}
    summarized: list[int] = []
    for notice in notices:
        row = notice.row
        if notice.outdated:
            _close(row, notice.outdated)
            continue
        if notice.only is None and row.event_type not in targets:
            targets[row.event_type], _ = resolve_staff_targets(db, row.event_type, client=client, cfg=cfg)
        mine = [notice.only] if notice.only else targets[row.event_type]
        if not mine:
            _close(row, "Nenhum destinatário ativo cadastrado para este setor.")
            # Assim aparece em "Mensagens que nao sairam" e sai se alguem for cadastrado logo
            row.provider, row.recipient_name = "local_audit", "Sem destinatário configurado"
            row.message = with_company_header(db, row.message, settings=settings)
            continue
        summarized.append(row.id)
        for name, phone in mine:
            people.setdefault(phone, (name, []))[1].append(notice)

    count = 0
    for phone, (name, mine) in people.items():
        for text in _summaries(mine, phone):
            record_targets(
                db,
                targets=[(name, phone)],
                mapped_type=OPENING_SUMMARY,
                department="equipe",
                reference_code=mine[0].row.reference_code if len(mine) == 1 else f"{len(mine)} avisos",
                message=with_company_header(db, text, settings=settings),
                client=client,
            )
            count += 1
    # O resumo guarda o texto inteiro. Se outro processo ja fez o dele, nada disto vale
    taken = db.execute(
        delete(NotificationDispatchLog)
        .where(NotificationDispatchLog.id.in_(summarized), waiting_for_opening())
        .execution_options(synchronize_session=False)
    )
    if taken.rowcount != len(summarized):
        db.rollback()
        return 0
    db.commit()
    return count


def _close(row: NotificationDispatchLog, reason: str) -> None:
    """Sai da espera e fica no historico."""
    row.status, row.error_message = "logged_only", reason
