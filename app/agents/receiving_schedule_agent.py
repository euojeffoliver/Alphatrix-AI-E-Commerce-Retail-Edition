"""Agente de agendamento de recebimento: organiza agenda de fornecedores de 2 em 2 horas com calendario."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any

from app.agents.base import (
    extract_delivery_id,
    extract_email,
    extract_iso_date,
    extract_iso_datetime,
    extract_json_fields_with_llm,
)
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn
from app.timezone_utils import now_brasilia, resolve_relative_iso_date_brasilia

_ADDRESS_PATTERN = re.compile(
    r"(?:endereço|endereco|para|em)\s*[:\-]?\s*((?:rua|av\.?|avenida|alameda|travessa|estrada|praça|praca)[^.\n]{5,180})",
    re.IGNORECASE,
)
_COMPANY_PATTERN = re.compile(
    r"(?:empresa|fornecedor|transportadora|distribuidora)\s*[:\-]?\s*([A-ZÀ-Ÿa-zà-ÿ0-9&.\-\s]{2,80})",
    re.IGNORECASE,
)
_DRIVER_PATTERN = re.compile(
    r"(?:entregador|motorista|meu nome [ée]|me chamo)\s*[:\-]?\s*([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){0,3})",
    re.IGNORECASE,
)
_QTY_PATTERN = re.compile(
    r"\b(\d+\s*(?:caixas?|volumes?|paletes?|itens?|unidades?|fardos?|pacotes?))\b",
    re.IGNORECASE,
)
_HOUR_PATTERN = re.compile(r"\b([01]?\d|2[0-3])(?::([0-5]\d)|\s*h(?:oras?)?\s*([0-5]\d)?)\b", re.IGNORECASE)


def _extract_address(text: str) -> str | None:
    match = _ADDRESS_PATTERN.search(text)
    return match.group(1).strip() if match else None


def _extract_company(text: str) -> str | None:
    match = _COMPANY_PATTERN.search(text)
    if not match:
        return None
    raw = re.split(
        r"[,;\n]|\b(?:entregador|motorista|quantidade|caixas|volumes|para|dia|hor[aá]rio|as|às)\b",
        match.group(1).strip(),
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip(" .:-")
    return raw if len(raw) >= 2 else None


def _extract_driver(text: str) -> str | None:
    match = _DRIVER_PATTERN.search(text)
    if not match:
        return None
    raw = re.split(
        r"[,;\n]|\b(?:empresa|fornecedor|transportadora|quantidade|caixas|volumes|para|dia|hor[aá]rio)\b",
        match.group(1).strip(),
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0].strip(" .:-")
    return raw.title() if len(raw) >= 2 else None


def _extract_item_quantity(text: str) -> str | None:
    match = _QTY_PATTERN.search(text)
    return match.group(1).strip() if match else None


def format_receiving_confirmation(data: dict[str, Any]) -> str:
    """Formata confirmacao limpa do recebimento agendado (sem emojis ou markdown)."""
    company_line = f"Empresa responsável: {data['company_name']}\n" if data.get("company_name") else ""
    driver_line = f"Entregador: {data['driver_name']}\n" if data.get("driver_name") else ""
    qty_line = (
        f"Quantidade de produtos: {data['item_quantity']}\n"
        if data.get("item_quantity")
        else "Quantidade de produtos: a conferir no recebimento\n"
    )
    date_label = data.get("date") or str(data.get("scheduled_start", ""))[:10]
    start_t = data.get("start_time") or str(data.get("scheduled_start", ""))[11:16]
    end_t = data.get("end_time") or str(data.get("scheduled_end", ""))[11:16]
    g_link = (
        f"Google Calendar: {data['google_event_link']}\n"
        if data.get("google_event_link")
        else ""
    )

    return (
        f"Recebimento #{data['delivery_id']} confirmado: {date_label}, janela de 2 horas ({start_t} às {end_t}).\n"
        f"{company_line}{driver_line}{qty_line}{g_link}"
        "Obrigatório trazer Nota Fiscal. Encaminhado ao setor responsável pelo recebimento e gestor de compras."
    )


def make_receiving_schedule_node(runtime: AgentRuntime):
    """Cria o no de recebimento: remarca, agenda ou abre o calendario com as janelas de 2 horas."""

    def receiving_schedule_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("receiving_schedule", state, runtime)
        day, start = _asked_time(turn.message)
        delivery_id = extract_delivery_id(turn.message)
        wants_change = any(word in turn.message.lower() for word in ("reagendar", "remarcar", "alterar entrega"))
        if wants_change and delivery_id and start:
            return _reschedule(turn, delivery_id, start)

        draft: dict[str, Any] = dict(turn.memory.get("receiving_draft") or {})
        _note_message(turn, draft, start)
        who = draft.get("company_name") and draft.get("driver_name")
        if runtime.llm is not None and not (draft.get("scheduled_start") and who):
            _note_with_ai(turn, draft)
            who = draft.get("company_name") and draft.get("driver_name")
        if draft.get("scheduled_start") and (who or draft.get("address")):
            return _book(turn, draft)
        return _open_calendar(turn, draft, day)

    return receiving_schedule_node


def _asked_time(message: str) -> tuple[str, str | None]:
    """O dia citado (sem dia, amanha) e o inicio completo, quando a hora tambem veio."""
    relative = resolve_relative_iso_date_brasilia(message)
    tomorrow = (now_brasilia() + timedelta(days=1)).strftime("%Y-%m-%d")
    day = extract_iso_date(message) or relative or tomorrow
    start = extract_iso_datetime(message)
    if not start and relative and (said := _HOUR_PATTERN.search(message)):
        hour, minute = int(said.group(1)), int(said.group(2) or said.group(3) or 0)
        start = f"{relative}T{hour:02d}:{minute:02d}:00-03:00"
    return day, start


def _reschedule(turn: AgentTurn, delivery_id: int, start: str) -> dict[str, Any]:
    changed = turn.use(
        "reschedule_delivery",
        delivery_id=delivery_id,
        new_scheduled_start=start,
        notes="Reagendado via setor de recebimento",
    )
    if not changed.get("ok"):
        free = changed.get("details", {}).get("available_slots_for_date", [])
        hint = f" Horários livres nesta data (de 2 em 2 horas): {', '.join(free[:6])}." if free else ""
        return turn.reply(
            turn.write(
                "Explique gentilmente que não foi possível reagendar neste horário e sugira os horários livres informados.",
                f"Não foi possível reagendar: {changed.get('error')}{hint}",
            )
        )
    data = changed["data"]
    return turn.reply(
        turn.write(
            "Você é o atendente do setor de recebimento de mercadorias da ALPHATRIX confirmando um reagendamento.\n"
            "Confirme de forma clara e amigável o número do recebimento, a nova janela exclusiva de 2 horas "
            "e lembre da obrigatoriedade da Nota Fiscal.",
            f"Recebimento #{data['delivery_id']} reagendado com sucesso para "
            f"{data['scheduled_start']} até {data['scheduled_end']} (janela exclusiva de 2 horas). "
            "O novo horário foi encaminhado ao setor responsável pelo recebimento. "
            "Lembre-se de trazer a Nota Fiscal.",
            required=[f"#{data['delivery_id']}"],
        )
    )


def _note_message(turn: AgentTurn, draft: dict[str, Any], start: str | None) -> None:
    said = {
        "company_name": _extract_company(turn.message),
        "driver_name": _extract_driver(turn.message),
        "item_quantity": _extract_item_quantity(turn.message),
        "address": _extract_address(turn.message),
        "supplier_email": extract_email(turn.message),
        "scheduled_start": start,
    }
    draft.update({key: value for key, value in said.items() if value})


def _note_with_ai(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """A IA so preenche o que as regras nao acharam."""
    fields = extract_json_fields_with_llm(
        runtime=turn.runtime,
        extraction_goal=(
            "Extraia dados informados pelo fornecedor ou entregador para agendamento de recebimento de mercadorias."
        ),
        state=turn.state,
        schema_hint=(
            '{"company_name": "nome da empresa/transportadora ou null", '
            '"driver_name": "nome do entregador ou null", '
            '"item_quantity": "quantidade de caixas/itens ou null", '
            '"scheduled_start": "data e hora ISO UTC se informada ex. 2026-12-22T10:00:00Z ou null", '
            '"address": "endereco caso especificado ou null"}'
        ),
        include_history=bool(turn.memory.get("receiving_in_progress")),
    )
    read = {
        key: str(fields.get(key) or "").strip()[:limit]
        for key, limit in {"company_name": 80, "driver_name": 80, "item_quantity": 60}.items()
    }
    read["scheduled_start"] = extract_iso_datetime(str(fields.get("scheduled_start") or ""))
    read["address"] = str(fields.get("address") or "").strip()[:180]
    draft.update({key: value for key, value in read.items() if value and not draft.get(key)})


def _book(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    booked = turn.use(
        "schedule_delivery",
        scheduled_start=draft["scheduled_start"],
        address=draft.get("address") or "Recebimento na loja — Setor de Estoque",
        company_name=draft.get("company_name"),
        driver_name=draft.get("driver_name"),
        item_quantity=draft.get("item_quantity"),
        supplier_email=draft.get("supplier_email"),
        notes="Agendado via chat de recebimento",
    )
    if not booked.get("ok"):
        return _offer_free_times(turn, draft)
    data = booked["data"]
    reply = turn.write(
        "Você é o atendente do setor de recebimento de mercadorias da ALPHATRIX confirmando um agendamento.\n"
        "Comunique de forma clara e amigável o número do agendamento, a data, a janela exclusiva de 2 horas "
        "e lembre da obrigatoriedade da Nota Fiscal para receber os produtos.",
        format_receiving_confirmation(data),
        required=[f"#{data['delivery_id']}"],
    )
    return turn.reply(
        reply,
        extracted_entities=turn.remember(
            receiving_in_progress=False, receiving_draft={}, last_completed_workflow="receiving_schedule"
        ),
    )


def _offer_free_times(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    """Horario ocupado: guarda o resto do rascunho e mostra o que ainda esta livre no dia."""
    day = draft["scheduled_start"][:10]
    calendar, free = _calendar(turn, day)
    reply = turn.write(
        "Você é o atendente de recebimento da ALPHATRIX explicando educadamente que o horário escolhido já está ocupado "
        "por outra entrega. Explique que trabalhamos com janelas exclusivas de 2 em 2 horas e convide o entregador "
        "a escolher um dos horários livres no calendário exibido logo abaixo.",
        "Esse horário já está reservado para outro recebimento. Para manter a organização, "
        "os agendamentos no mesmo dia funcionam de 2 em 2 horas sem sobreposição.\n\n"
        f"Horários livres em {calendar.get('date', day)}: {free or 'sem horários livres nesta data'}.\n"
        "Escolha outro horário disponível no calendário abaixo para concluir o agendamento.",
    )
    return _with_calendar(turn, reply, calendar, {k: v for k, v in draft.items() if k != "scheduled_start"})


def _open_calendar(turn: AgentTurn, draft: dict[str, Any], day: str) -> dict[str, Any]:
    calendar, free = _calendar(turn, day)
    reply = turn.write(
        "Você é o atendente do setor de recebimento de mercadorias da ALPHATRIX respondendo em NO MÁXIMO 3 linhas curtas. "
        "Diga que abriu o calendário abaixo (janelas de 2h), peça empresa/entregador/horário e lembre da Nota Fiscal obrigatória.",
        f"Agendamento de recebimento (janelas de 2 em 2 horas) em {calendar.get('date', day)} — livres: {free or 'sem vagas'}.\n"
        "Informe no calendário abaixo: empresa, entregador, horário e volumes. Obrigatório trazer Nota Fiscal.",
    )
    return _with_calendar(turn, reply, calendar, draft)


def _calendar(turn: AgentTurn, day: str) -> tuple[dict[str, Any], str]:
    """A agenda do dia e os horarios livres ja em texto."""
    calendar = turn.use("check_delivery_schedule", target_date=day).get("data", {})
    return calendar, ", ".join(slot["time"] for slot in calendar.get("all_slots", []) if slot.get("available"))


def _with_calendar(
    turn: AgentTurn, reply: str, calendar: dict[str, Any], draft: dict[str, Any]
) -> dict[str, Any]:
    return turn.reply(
        reply,
        extracted_entities=turn.remember(
            receiving_in_progress=True,
            receiving_draft=draft,
            ui_widget="receiving_calendar",
            widget_data={**calendar, "draft": draft},
        ),
    )
