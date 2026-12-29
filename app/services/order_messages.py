"""Textos do pos-compra para cliente, equipe e entregador, e o link de confirmacao da entrega.

O nome da empresa nao aparece aqui: quem envia (`notify_customer` e `dispatch_staff_notification`)
coloca no topo de toda mensagem.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import Customer, Order
from app.schemas.order import is_pickup_address
from app.services import opening_hours
from app.services.panel_settings_service import get_panel_setting
from app.services.public_address_service import public_base_url
from app.services.staff_notifications import (
    TRACK_LINE,
    build_checkout_pickup_message,
    clean_line,
    format_order_notice,
    items_block,
    notify_customer,
)
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import closed_days, describe_closed_days, describe_opening, next_opening, now_brasilia


PAYMENT_LABELS: dict[str, str] = {
    "pickup_pix": "PIX na retirada",
    "pickup_card": "Cartão na retirada",
    "pickup_cash": "Dinheiro na retirada",
    "simulated_pix": "PIX",
    "simulated_credit_card": "Cartão de Crédito",
    "simulated_boleto": "Boleto Bancário",
    "mercadopago_sandbox": "Pagamento de teste",
    "mercadopago_pix": "Mercado Pago PIX",
    "mercadopago_checkout": "Mercado Pago (PIX / Cartão)",
}


def is_pickup_order(order: Order) -> bool:
    """O pedido sai pelo balcao? Vale para checkout, reserva paga online e pedidos antigos."""
    if Decimal(order.shipping_fee or 0) > 0:
        return False  # quem pagou frete espera receber em casa
    notes = (order.notes or "").lower()
    return (
        (order.payment_method or "").startswith("pickup_")
        or is_pickup_address(order.shipping_address)
        # So o texto do sistema: o cliente pode citar a retirada no recado de uma entrega
        or notes.startswith(("retirada na loja | cliente:", "origem: reserva "))
    )


def has_on_request(order: Order) -> bool:
    """O pedido tem algo que a loja precisa buscar com o fornecedor?"""
    return any(item.on_request for item in order.items)


def money(value: Decimal | float | int) -> str:
    """1234.5 -> 'R$ 1.234,50'."""
    text = f"{Decimal(value):,.2f}"
    return "R$ " + text.replace(",", "_").replace(".", ",").replace("_", ".")


def add_business_days(start: date, days: int, closed: frozenset[date] = frozenset()) -> date:
    """Soma dias uteis pulando fins de semana e os dias fechados marcados no painel."""
    current = start
    while days > 0:
        current += timedelta(days=1)
        if current.weekday() < 5 and current not in closed:
            days -= 1
    return current


def buyer_contact(db: Session, order: Order) -> tuple[str | None, str | None]:
    """Nome e telefone de quem comprou; e com essa pessoa que a loja fala sobre o pedido."""
    customer = db.get(Customer, order.customer_id) if order.customer_id else None
    name = (customer.name if customer else None) or order.recipient_name
    phone = ((customer.phone if customer else None) or order.recipient_phone or "").strip()
    return name, phone or None


def _delivery_days(store: dict[str, Any]) -> int | None:
    raw = str((store.get("business_hours") or {}).get("delivery_days") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else None


def _delivery_limit(store: dict[str, Any]) -> date | None:
    """Ultimo dia do prazo. Com a loja fechada, conta a partir do dia em que ela abre."""
    days = _delivery_days(store)
    if days is None:
        return None
    hours, now = store.get("business_hours"), now_brasilia()
    opening = None if opening_hours.is_open(hours, now) else next_opening(now, hours)
    return add_business_days((opening or now).date(), days, closed_days(hours))


def _received(store: dict[str, Any], *, on_request: bool = False) -> str:
    """Primeira frase da confirmacao: diz quando a loja comeca a preparar."""
    what = "sua encomenda" if on_request else "seu pedido"
    hours, now = store.get("business_hours"), now_brasilia()
    if opening_hours.is_open(hours, now):
        return f"Recebemos {what} e já vamos {'falar com o fornecedor' if on_request else 'preparar'}."
    opening = next_opening(now, hours)
    if opening is None:
        return f"Recebemos {what}."
    starts = "fala com o fornecedor" if on_request else "começa a preparar"
    return f"Recebemos {what}. A loja está fechada agora e {starts} {describe_opening(opening, now)}."


def _store_place(store: dict[str, Any]) -> list[str]:
    source = store.get("business_hours") or {}
    labels = (("mon_fri", "segunda a sexta"), ("saturday", "sábado"), ("sunday", "domingo"))
    hours = ", ".join(
        f"{label} {'fechado' if source[key] == 'Fechado' else 'das ' + source[key]}"
        for key, label in labels
        if source.get(key)
    )
    lines = [f"Retirar em: {clean_line(store.get('address'), 'Consulte a loja')}"]
    if hours:
        lines.append(f"Horário: {hours}")
    if closed := describe_closed_days(source, days_ahead=15):
        lines.append(f"Não abre em: {closed}")
    return lines


def _items(order: Order, *, with_sku: bool = False) -> list[str]:
    return [
        f"{int(it.quantity)}x {clean_line(it.product_name, 'Produto')}"
        + (f" ({it.product_sku})" if with_sku else "")
        + (", sob encomenda" if it.on_request else "")
        for it in order.items
    ]


def _request_lines(order: Order) -> list[str]:
    """Prazo dito na compra e o detalhe que o cliente escreveu, como o tamanho."""
    several = len(order.items) > 1
    lines = []
    for item in order.items:
        which = f" ({clean_line(item.product_name, 'Produto')})" if several else ""
        if item.on_request:
            lines.append(f"Prazo estimado{which}: {clean_line(item.request_days, 'A loja vai combinar com o cliente')}")
        if item.request_note:
            lines.append(f"Detalhe{which}: {clean_line(item.request_note, '')}")
    return lines


def build_customer_message(
    kind: str,
    *,
    order: Order,
    name: str | None,
    store: dict[str, Any],
    amount: Decimal | None = None,
    link: str | None = None,
) -> str:
    """Mensagem ao cliente, no mesmo formato dos avisos da equipe.

    `kind`: paid, received (vai pagar depois), ready, shipped, delivered, cancelled, refunded, pay_reminder.
    """
    pickup = is_pickup_order(order)
    items = items_block(_items(order))
    total = f"Total: {money(order.total_amount)}"
    deliver_to = f"Entregar em: {clean_line(order.shipping_address, 'Não informado')}"
    help_line = "Em caso de dúvida, responda esta mensagem."

    on_request = has_on_request(order)

    if kind in {"paid", "received"}:
        title = "Confirmado, retirada na loja" if pickup else "Confirmado, entrega"
        if on_request:
            title = f"Encomenda confirmada, {'retirada na loja' if pickup else 'entrega'}"
        payment = "Aprovado"
        if kind == "received":
            payment = PAYMENT_LABELS.get(order.payment_method or "", "A combinar com a loja")
        details = [f"Pagamento: {payment}", *items, *_request_lines(order), total]
        if pickup:
            details += _store_place(store)
            if kind == "received" and order.pickup_deadline:
                details.append(f"Retirar até: {order.pickup_deadline:%d/%m/%Y}")
        elif on_request:
            details.append(deliver_to)
        else:
            limit = _delivery_limit(store)
            details += [
                deliver_to,
                f"Prazo: até {limit:%d/%m/%Y}" if limit else "Prazo: A loja vai combinar a data com você",
            ]
        if notes := _buyer_notes(order):
            details.append(f"Observações: {clean_line(notes, '')}")
        steps = ["Aguarde o aviso de que está pronto antes de ir à loja."] if pickup else []
        steps.append(f"{TRACK_LINE}{link}" if link else help_line)
        action = " ".join(steps)
    elif kind == "ready":
        title = "Pronto para retirada"
        details = [*items, *_store_place(store)]
        if order.payment_status == "pay_on_pickup":
            details += ["Pagamento: Na retirada", total]
            if order.pickup_deadline:
                details.append(f"Retirar até: {order.pickup_deadline:%d/%m/%Y}")
        action = "Apresente o código do pedido na retirada."
    elif kind == "shipped":
        title = "Saiu para entrega"
        details = [*items, deliver_to]
        action = "Deixe alguém em casa para receber."
    elif kind == "delivered":
        title = "Retirado" if pickup else "Entregue"
        details = items
        action = "Confira os itens. Se algo não estiver certo, responda esta mensagem."
    elif kind == "cancelled":
        title = "Cancelado"
        details = [*items, total]
        if order.payment_status == "paid":
            details.append("Pagamento: A loja vai tratar com você a devolução do valor")
        elif order.pickup_deadline and order.pickup_deadline < now_brasilia().date():
            details.append(f"Motivo: O prazo para retirar terminou em {order.pickup_deadline:%d/%m/%Y}")
        action = help_line
    elif kind == "refunded":
        title = "Valor devolvido"
        details = [
            f"Valor: {money(amount or 0)}",
            "Prazo: Depende da forma de pagamento. No cartão, pode vir na próxima fatura",
        ]
        action = help_line
    elif kind == "pay_reminder":
        title = "Aguardando pagamento"
        details = [*items, total]
        action = f"Pague para confirmar o pedido{f': {link}' if link else '.'}"
        action += "\nSe já pagou, desconsidere. Sem o pagamento, o pedido é cancelado automaticamente."
    else:
        raise ValueError(f"Mensagem desconhecida: {kind}")
    notice = format_order_notice(
        kind=title,
        customer_name=name,
        code=order.order_number,
        details=details,
        action=action,
        show_phone=False,
    )
    return f"{_received(store, on_request=on_request)}\n\n{notice}" if kind in {"paid", "received"} else notice


# O cliente acompanha as etapas pelo link; estas mensagens so saem se a loja ligar
ORDER_NOTICES_KEY = "order_notices"
ORDER_NOTICES_DEFAULTS: dict[str, Any] = {"shipped": False, "delivered": False}


def customer_is_told(db: Session, kind: str) -> bool:
    """A loja deixou este aviso ligado?"""
    return bool(get_panel_setting(db, ORDER_NOTICES_KEY, ORDER_NOTICES_DEFAULTS).get(kind, True))


def notify_order_customer(
    db: Session,
    settings: Settings,
    *,
    order: Order,
    kind: str,
    amount: Decimal | None = None,
    link: str | None = None,
    wuzapi_transport: httpx.BaseTransport | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Avisa quem comprou. Devolve o status do envio, `disabled` ou `missing_customer_phone`."""
    if not customer_is_told(db, kind):
        return {"status": "disabled", "error": None}
    name, phone = buyer_contact(db, order)
    if phone is None:
        return {"status": "missing_customer_phone", "error": None}
    if kind in {"paid", "received"} and (base_url := public_base_url(db, settings)):
        link = f"{base_url}/pedidos/{order.order_number}"
    return notify_customer(
        db,
        settings,
        phone=phone,
        name=name,
        event_type=f"order_{kind}",
        reference_code=order.order_number,
        message=build_customer_message(
            kind,
            order=order,
            name=name,
            store=get_store_settings_snapshot(db, settings=settings),
            amount=amount,
            link=link,
        ),
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )


def _buyer_notes(order: Order) -> str | None:
    """So o que o cliente escreveu: o checkout guarda junto a retirada, o nome e o telefone."""
    if " | " not in (order.notes or ""):
        return (order.notes or "").strip() or None
    automatic = ("retirada na loja", "cliente:", "telefone:", "origem: reserva")
    parts = [part.strip() for part in (order.notes or "").split(" | ")]
    return " | ".join(p for p in parts if p and not p.lower().startswith(automatic)) or None


def build_paid_order_staff_message(db: Session, order: Order, *, is_test: bool) -> str:
    """Pedido pago online, para quem separa no estoque."""
    name, phone = buyer_contact(db, order)
    pickup = is_pickup_order(order)
    on_request = has_on_request(order)
    title = f"Pago online, {'retirada na loja' if pickup else 'entrega'}"
    action = "Separar os itens. Não cobrar o cliente."
    if on_request:
        title = f"Sob encomenda, {'retirada na loja' if pickup else 'entrega'}"
        action = (
            'Comprar com o fornecedor. Quando o produto chegar, marque o pedido como "Chegou na loja". '
            "Se o fornecedor não tiver, avise o gestor para cancelar o pedido e devolver o valor."
        )
    elif pickup:
        action += " Na retirada, confira no sistema o número do pedido e o nome do cliente."
    return format_order_notice(
        kind=title,
        customer_name=name,
        customer_phone=phone,
        code=order.order_number,
        details=[
            *(["Motivo: O cliente pagou por um produto sem estoque, vendido sob encomenda"] if on_request else []),
            "Pagamento: Já aprovado" + (" (TESTE, sem dinheiro real)" if is_test else ""),
            *items_block(_items(order, with_sku=True)),
            *_request_lines(order),
            f"Total: {money(order.total_amount)}",
            f"Observações: {clean_line(_buyer_notes(order), 'Nenhuma')}",
        ],
        action=action,
    )


def build_new_order_staff_message(order: Order) -> str:
    """Pedido que ainda sera pago, para quem separa no estoque."""
    return build_checkout_pickup_message(
        order_number=order.order_number,
        customer_name=order.recipient_name,
        customer_phone=order.recipient_phone,
        payment_label=PAYMENT_LABELS.get(order.payment_method or "", order.payment_method or ""),
        items_lines=[
            f"{it.quantity}x {it.product_name} ({it.product_sku}) - {money(it.line_total)}" for it in order.items
        ],
        total=money(order.total_amount),
        is_pickup=is_pickup_order(order),
        notes=_buyer_notes(order),
    )


# Sem isto, a equipe pode achar que o entregador ja foi chamado
COURIER_COMES_LATER = '\n\nEntregador: só é avisado quando você marcar o pedido como "Em preparação".'


def build_order_brief(db: Session, order: Order) -> str:
    """O pedido em poucas linhas, para o resumo que a equipe recebe quando a loja abre."""
    name, _phone = buyer_contact(db, order)
    payment = "já pago" if order.payment_status == "paid" else "a pagar"
    lines = [
        f"Código do Pedido: {order.order_number} ({'retirada na loja' if is_pickup_order(order) else 'entrega'})",
        f"Cliente: {clean_line(name, 'Não informado')}",
        *items_block(_items(order, with_sku=True)),
        *_request_lines(order),
        f"Total: {money(order.total_amount)}, {payment}",
    ]
    if notes := _buyer_notes(order):
        lines.append(f"Observações: {clean_line(notes, '')}")
    return "\n".join(lines)


def build_courier_message(db: Session, settings: Settings, order: Order) -> str:
    """Nova entrega. Nunca leva produto, valor nem forma de pagamento. O link entra depois, um para cada pessoa."""
    store = get_store_settings_snapshot(db, settings=settings)
    name, phone = buyer_contact(db, order)
    limit = _delivery_limit(store)
    details = [
        f"Local de Retirada: {clean_line(store.get('address'), 'Consulte o endereço da loja')}",
        f"Local de Entrega: {clean_line(order.shipping_address, 'Não informado')}",
        "",
    ]
    if limit:
        details.append(f"Prazo: até {limit:%d/%m/%Y}")
    details.append(f"Observação: {clean_line(_buyer_notes(order), 'Nenhuma')}")
    separating = order.status == "preparing" and order.ready_for_pickup_at is None
    situation = (
        "O pedido está em preparação, e avisamos quando estiver pronto." if separating else "O pedido já está pronto."
    )
    return format_order_notice(
        kind="Entrega Solicitada",
        # Quem recebe pode nao ser quem comprou
        customer_name=order.recipient_name or name,
        customer_phone=order.recipient_phone or phone,
        code=order.order_number,
        details=details,
        action=f"Retirar na loja e entregar ao cliente. {situation}",
    )


def build_courier_update(order: Order, subject: str, action: str) -> str:
    """Aviso curto sobre uma entrega que a pessoa ja conhece."""
    return f"Pedido: {subject}\n\nCódigo do Pedido: {order.order_number}\n\nAção: {action}"
