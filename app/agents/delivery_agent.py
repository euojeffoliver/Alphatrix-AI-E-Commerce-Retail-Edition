"""Agente de recebimento e entregas: organiza agenda de fornecedores de 2 em 2 horas com calendario."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_delivery_id,
    extract_iso_date,
    extract_iso_datetime,
    next_trace,
)
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool

DELIVERY_SYSTEM_PROMPT = (
    "Você é o Agente de Recebimento e Entregas da AKITEM. Organize entregas de fornecedores em janelas "
    "exclusivas de 2 em 2 horas no mesmo dia, coletando nome da empresa, nome do entregador e quantidade de "
    "itens ou caixas, lembrando sempre da obrigatoriedade da Nota Fiscal."
)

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

    return (
        f"Agendamento de recebimento #{data['delivery_id']} confirmado.\n\n"
        f"Data: {date_label}\n"
        f"Horário exclusivo (janela de 2 horas): {start_t} às {end_t}\n"
        f"{company_line}{driver_line}{qty_line}"
        "Aviso obrigatório: não esqueça de trazer a Nota Fiscal. Sem a nota fiscal a loja não consegue efetuar o recebimento dos produtos.\n\n"
        "Seu agendamento já foi encaminhado para o setor responsável pelo recebimento e os responsáveis de compras já foram avisados para preparar o estoque."
    )


def make_delivery_node(runtime: AgentRuntime):
    """Cria o no de recebimento/entregas com janelas exclusivas de 2h e calendario interativo."""

    def delivery_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}
        message = state.get("current_message", "").strip()
        lower = message.lower()
        new_tools: list[dict[str, Any]] = []

        delivery_id = extract_delivery_id(message)
        iso_dt = extract_iso_datetime(message)
        default_date = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        iso_date = extract_iso_date(message) or default_date

        # 1. Reagendamento de recebimento existente
        if any(kw in lower for kw in ("reagendar", "remarcar", "alterar entrega")) and delivery_id and iso_dt:
            res = execute_authorized_tool(
                agent_name="delivery",
                tool_name="reschedule_delivery",
                tool_args={
                    "delivery_id": delivery_id,
                    "new_scheduled_start": iso_dt,
                    "notes": "Reagendado via setor de recebimento",
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(res)
            if res.get("ok"):
                d = res["data"]
                reply = (
                    f"Recebimento #{d['delivery_id']} reagendado com sucesso para "
                    f"{d['scheduled_start']} até {d['scheduled_end']} (janela exclusiva de 2 horas). "
                    "O novo horário foi encaminhado ao setor responsável pelo recebimento. "
                    "Lembre-se de trazer a Nota Fiscal."
                )
            else:
                avail = res.get("details", {}).get("available_slots_for_date", [])
                alt_txt = f" Horários livres nesta data (de 2 em 2 horas): {', '.join(avail[:6])}." if avail else ""
                reply = f"Não foi possível reagendar: {res.get('error')}{alt_txt}"
            return {
                "assigned_agent": "delivery",
                "agent_trace": next_trace(state, "delivery"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "final_response": reply,
                "execution_status": "completed",
            }

        # Atualiza rascunho multi-turno de recebimento
        draft: dict[str, Any] = dict(recent_entities.get("receiving_draft") or {})
        found_company = _extract_company(message)
        found_driver = _extract_driver(message)
        found_qty = _extract_item_quantity(message)
        found_address = _extract_address(message)

        if found_company:
            draft["company_name"] = found_company
        if found_driver:
            draft["driver_name"] = found_driver
        if found_qty:
            draft["item_quantity"] = found_qty
        if found_address:
            draft["address"] = found_address
        if iso_dt:
            draft["scheduled_start"] = iso_dt

        # 2. Agenda diretamente se ja temos data+hora e dados da empresa/entregador ou endereco
        can_book = bool(
            draft.get("scheduled_start")
            and (
                (draft.get("company_name") and draft.get("driver_name"))
                or draft.get("address")
            )
        )
        if can_book:
            res = execute_authorized_tool(
                agent_name="delivery",
                tool_name="schedule_delivery",
                tool_args={
                    "scheduled_start": draft["scheduled_start"],
                    "address": draft.get("address") or "Recebimento Loja AKITEM — Setor de Estoque",
                    "company_name": draft.get("company_name"),
                    "driver_name": draft.get("driver_name"),
                    "item_quantity": draft.get("item_quantity"),
                    "notes": "Agendado via chat de recebimento",
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(res)
            extracted = dict(state.get("extracted_entities") or {})
            if res.get("ok"):
                d = res["data"]
                extracted["receiving_in_progress"] = False
                extracted["receiving_draft"] = {}
                reply = format_receiving_confirmation(d)
                return {
                    "assigned_agent": "delivery",
                    "agent_trace": next_trace(state, "delivery"),
                    "iteration_count": iteration,
                    "tool_results": existing_tools + new_tools,
                    "extracted_entities": extracted,
                    "final_response": reply,
                    "execution_status": "completed",
                }
            # Conflito na janela de 2 horas -> consulta horarios livres e abre o calendario
            sched_res = execute_authorized_tool(
                agent_name="delivery",
                tool_name="check_delivery_schedule",
                tool_args={"target_date": draft["scheduled_start"][:10]},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(sched_res)
            sdata = sched_res.get("data", {})
            free_times = [s["time"] for s in sdata.get("all_slots", []) if s.get("available")]
            free_txt = ", ".join(free_times) if free_times else "sem horários livres nesta data"
            extracted["receiving_in_progress"] = True
            extracted["receiving_draft"] = {k: v for k, v in draft.items() if k != "scheduled_start"}
            extracted["ui_widget"] = "receiving_calendar"
            extracted["widget_data"] = {**sdata, "draft": extracted["receiving_draft"]}
            reply = (
                "Esse horário já está reservado para outro recebimento. Para manter a organização, "
                "os agendamentos no mesmo dia funcionam de 2 em 2 horas sem sobreposição.\n\n"
                f"Horários livres em {sdata.get('date', iso_date)}: {free_txt}.\n"
                "Escolha outro horário disponível no calendário abaixo para concluir o agendamento."
            )
            return {
                "assigned_agent": "delivery",
                "agent_trace": next_trace(state, "delivery"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 3. Consulta horarios livres (2 em 2 horas) e abre o calendario interativo no chat
        sched_res = execute_authorized_tool(
            agent_name="delivery",
            tool_name="check_delivery_schedule",
            tool_args={"target_date": iso_date},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(sched_res)
        sdata = sched_res.get("data", {})
        free_times = [s["time"] for s in sdata.get("all_slots", []) if s.get("available")]

        extracted = dict(state.get("extracted_entities") or {})
        extracted["receiving_in_progress"] = True
        extracted["receiving_draft"] = draft
        extracted["ui_widget"] = "receiving_calendar"
        extracted["widget_data"] = {**sdata, "draft": draft}

        reply = (
            "Vou encaminhar seu agendamento para o setor de recebimento de mercadorias da AKITEM.\n\n"
            "Para manter a organização da loja, os recebimentos no mesmo dia acontecem de 2 em 2 horas "
            "(janelas exclusivas, sem sobrepor outra entrega já agendada).\n"
            f"Horários livres em {sdata.get('date', iso_date)}: {', '.join(free_times) if free_times else 'sem vagas nesta data'}.\n\n"
            "Preencha no calendário abaixo (ou informe por aqui):\n"
            "- Nome da empresa responsável pela entrega\n"
            "- Nome do entregador\n"
            "- Quantidade de produtos ou caixas (opcional)\n"
            "- Data e horário livre desejado\n\n"
            "Importante: não esqueça a Nota Fiscal. Sem a nota fiscal, a loja não consegue efetuar o recebimento."
        )
        return {
            "assigned_agent": "delivery",
            "agent_trace": next_trace(state, "delivery"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "extracted_entities": extracted,
            "final_response": reply,
            "execution_status": "completed",
        }

    return delivery_node
