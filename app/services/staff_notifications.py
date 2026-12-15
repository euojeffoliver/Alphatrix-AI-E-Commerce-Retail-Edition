"""Despacho desacoplado de avisos internos para a equipe da loja (Estoque e Compras).

Na operacao real em varejo, estes avisos podem ser enviados via Evolution API ou WhatsApp
Business API para o numero dos responsaveis; nesta versao local o adaptador registra o
aviso estruturado em log e disponibiliza no painel administrativo sem disparo pago externo.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StaffNotification:
    """Aviso interno estruturado encaminhado para um setor responsavel da loja."""

    department: str  # "estoque" | "compras"
    event_type: str  # "reservation" | "exchange" | "receiving_delivery"
    message: str
    reference_code: str | None = None
    channel: str = "simulated_staff_whatsapp"
    dispatched_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class StaffNotificationAdapter(Protocol):
    """Contrato para plugar Evolution API / WhatsApp Business no futuro sem mudar agentes."""

    adapter_name: str

    def send(self, notification: StaffNotification) -> dict[str, Any]: ...


class SimulatedStaffWhatsAppAdapter:
    """Adaptador local gratuito que registra o aviso interno com rastreabilidade."""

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


def build_stock_reservation_message(
    *,
    customer_name: str | None,
    product_name: str,
    product_sku: str,
    quantity: int,
    reservation_code: str,
) -> str:
    """Monta aviso de reserva encaminhado aos responsaveis pelo estoque."""
    who = (customer_name or "").strip() or "Cliente do WhatsApp"
    return (
        f"Reserva para retirada ({reservation_code}): {who} reservou {quantity}x "
        f"{product_name} ({product_sku}). Separar no estoque para pagamento e retirada na loja."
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
) -> str:
    """Monta aviso de troca encaminhado aos responsaveis pelo estoque."""
    when_txt = (
        f"no dia/horário {preferred_schedule}"
        if preferred_schedule
        else "para perícia presencial na loja (horário a confirmar)"
    )
    photo_txt = " | Foto do produto anexada" if has_photo else ""
    return (
        f"{customer_name} tem agendamento {when_txt} para trocar o produto {product_label} "
        f"(Protocolo {protocol} | Pedido {order_number} | Pagamento: {payment_method} | "
        f"Motivo/Defeito: {defect_description}{photo_txt})."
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
) -> str:
    """Monta aviso antecipado de recebimento encaminhado aos responsaveis de compras."""
    company = (company_name or "").strip() or "Fornecedor"
    driver = (driver_name or "").strip() or "Não informado"
    qty = (item_quantity or "").strip() or "a conferir no recebimento"
    return (
        f"Recebimento agendado (#{delivery_id}): empresa {company} (entregador: {driver}, "
        f"volumes: {qty}) marcada para {date_label} das {start_time} às {end_time}. "
        "Preparar o estoque e conferir a Nota Fiscal obrigatória."
    )


def dispatch_staff_notification(
    *,
    department: str,
    event_type: str,
    message: str,
    reference_code: str | None = None,
    adapter: StaffNotificationAdapter | None = None,
) -> dict[str, Any]:
    """Despacha um aviso estruturado para o setor interno da loja."""
    notif = StaffNotification(
        department=department,
        event_type=event_type,
        message=message,
        reference_code=reference_code,
        channel=(adapter or _default_adapter).adapter_name,
        dispatched_at=datetime.now(timezone.utc).isoformat(),
    )
    return (adapter or _default_adapter).send(notif)
