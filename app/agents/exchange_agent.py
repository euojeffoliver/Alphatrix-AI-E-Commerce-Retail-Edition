"""Agente de trocas: coleta numero do pedido, nome, pagamento, orienta pericia e encaminha ao setor."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_product_search_term,
    extract_sku,
    next_trace,
)
from app.agents.state import AgentRuntime, AgentState
from app.services.staff_notifications import (
    build_stock_exchange_message,
    dispatch_staff_notification,
)
from app.tools.registry import execute_authorized_tool

EXCHANGE_SYSTEM_PROMPT = (
    "Você é o Agente de Trocas da AKITEM. Colete número do pedido, nome do cliente, forma de pagamento, "
    "foto do produto (opcional) e dia/horário preferido para a troca na loja; oriente levar o produto na "
    "embalagem sem marcas de uso com nota fiscal para perícia e encaminhe aviso aos responsáveis do estoque. "
    "Sem emojis e sem markdown."
)

_SCHEDULE_RE = re.compile(
    r"((?:dia\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?|amanh[ãa]|hoje|\b20\d{2}-\d{2}-\d{2}\b)"
    r"(?:\s*(?:[àa]s|as)?\s*\d{1,2}(?::\d{2}|h\d{0,2}))?)",
    re.IGNORECASE,
)

_ORDER_NUM_RE = re.compile(
    r"(?:pedido\s*(?:n[º°o]?|numero|número)?\s*[:#-]?\s*([A-Z0-9-]{3,32}))|"
    r"\b(AKI-\d{8}-[A-Z0-9]{4,8})\b|"
    r"#([A-Z0-9-]{3,24})",
    re.IGNORECASE,
)

_NAME_RE = re.compile(
    r"(?:meu nome [ée]|me chamo|nome(?:\s+do\s+cliente)?\s*[:\-]|cliente\s*[:\-]|sou\s+(?:o|a)?)\s*"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){1,3})",
    re.IGNORECASE,
)

_PAYMENT_PATTERNS: tuple[tuple[str, str], ...] = (
    ("pix", "PIX"),
    ("cartão de crédito", "Cartão de Crédito"),
    ("cartao de credito", "Cartão de Crédito"),
    ("crédito", "Cartão de Crédito"),
    ("credito", "Cartão de Crédito"),
    ("cartão de débito", "Cartão de Débito"),
    ("cartao de debito", "Cartão de Débito"),
    ("débito", "Cartão de Débito"),
    ("debito", "Cartão de Débito"),
    ("cartão", "Cartão"),
    ("cartao", "Cartão"),
    ("dinheiro", "Dinheiro"),
    ("boleto", "Boleto Bancário"),
)

_NON_NAME_WORDS = {
    "quero", "preciso", "trocar", "troca", "pedido", "numero", "número", "pagamento",
    "forma", "paguei", "pix", "cartao", "cartão", "credito", "crédito", "debito",
    "débito", "dinheiro", "boleto", "produto", "defeito", "nota", "fiscal", "loja",
    "cafeteira", "chaleira", "garrafa", "caixa", "fone", "luminaria", "difusor",
}


def _extract_order_number(text: str) -> str | None:
    m = _ORDER_NUM_RE.search(text)
    if m:
        raw = m.group(1) or m.group(2) or m.group(3)
        if raw and any(ch.isdigit() for ch in raw):
            return raw.strip().upper()
    # Aceita codigo numerico isolado (ex.: "4580, Maria Silva, PIX")
    nums = re.findall(r"\b\d{4,12}\b", text)
    if nums:
        return nums[0]
    return None


def _extract_payment_method(text: str) -> str | None:
    lower = text.lower()
    for kw, label in _PAYMENT_PATTERNS:
        if kw in lower:
            return label
    return None


def _extract_customer_name(text: str) -> str | None:
    m = _NAME_RE.search(text)
    if m:
        candidate = re.split(
            r"\b(?:paguei|pagamento|pedido|via|no|na|com|por|da|do|porque)\b",
            m.group(1).strip(),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ,.-")
        if len(candidate.split()) >= 2:
            return candidate.title()

    # Fallback para respostas separadas por virgula ou linha (ex.: "Pedido 4580, Carlos Souza, PIX")
    for part in re.split(r"[,;\n]+", text):
        cleaned = part.strip(" .:-")
        words = cleaned.split()
        if 2 <= len(words) <= 4 and all(w.isalpha() for w in words):
            if not any(w.lower() in _NON_NAME_WORDS for w in words):
                return " ".join(words).title()
    return None


def _extract_preferred_schedule(text: str) -> str | None:
    m = _SCHEDULE_RE.search(text)
    return m.group(1).strip() if m else None


def make_exchange_node(runtime: AgentRuntime):
    """Cria o no de trocas com coleta estruturada antes de encaminhar ao setor responsavel."""

    def exchange_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}
        message = state.get("current_message", "").strip()
        new_tools: list[dict[str, Any]] = []

        # Mantem rascunho de coleta multi-turno na memoria de 10 minutos
        draft: dict[str, Any] = dict(recent_entities.get("exchange_draft") or {})

        found_order = _extract_order_number(message)
        found_name = _extract_customer_name(message)
        found_payment = _extract_payment_method(message)
        found_schedule = _extract_preferred_schedule(message)

        if found_order:
            draft["order_number"] = found_order
        if found_name:
            draft["customer_name"] = found_name
        if found_payment:
            draft["payment_method"] = found_payment
        if found_schedule:
            draft["preferred_schedule"] = found_schedule

        # Registra foto do produto/defeito enviada durante o fluxo de troca
        if state.get("modality") == "image":
            media_ctx = state.get("media_context") or {}
            draft["photo_received"] = True
            if media_ctx.get("summary"):
                draft["photo_summary"] = str(media_ctx["summary"])[:200]

        # Tenta identificar produto ou observacao se mencionado pelo cliente
        sku = extract_sku(message)
        if sku and not draft.get("product_id"):
            prod_res = execute_authorized_tool(
                agent_name="exchange",
                tool_name="get_product_details",
                tool_args={"identifier": sku},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(prod_res)
            if prod_res.get("ok"):
                draft["product_id"] = prod_res["data"]["id"]
                draft["product_description"] = f"{prod_res['data']['name']} ({prod_res['data']['sku']})"
        elif not draft.get("product_id"):
            term = extract_product_search_term(message)
            if term and len(term) >= 4:
                s_res = execute_authorized_tool(
                    agent_name="exchange",
                    tool_name="search_products",
                    tool_args={"query": term, "limit": 1},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(s_res)
                items = s_res.get("data", {}).get("items", []) if s_res.get("ok") else []
                if items:
                    draft["product_id"] = items[0]["id"]
                    draft["product_description"] = f"{items[0]['name']} ({items[0]['sku']})"

        if any(kw in message.lower() for kw in ("defeito", "quebr", "avaria", "risco", "nao liga", "não liga", "obs", "motivo")):
            draft["observation"] = message

        missing: list[str] = []
        if not draft.get("order_number"):
            missing.append("Número do pedido")
        if not draft.get("customer_name"):
            missing.append("Nome completo do cliente")
        if not draft.get("payment_method"):
            missing.append("Forma de pagamento utilizada (ex.: PIX, Cartão de Crédito, Débito ou Dinheiro)")

        # Enquanto faltar algum dado obrigatorio, coleta antes de finalizar e encaminhar
        if missing:
            collected_lines: list[str] = []
            if draft.get("order_number"):
                collected_lines.append(f"Número do pedido: {draft['order_number']}")
            if draft.get("customer_name"):
                collected_lines.append(f"Nome do cliente: {draft['customer_name']}")
            if draft.get("payment_method"):
                collected_lines.append(f"Forma de pagamento: {draft['payment_method']}")
            if draft.get("preferred_schedule"):
                collected_lines.append(f"Dia/horário preferido: {draft['preferred_schedule']}")
            if draft.get("photo_received"):
                collected_lines.append("Foto do produto: anexada com sucesso")

            intro = (
                "Vou redirecionar seu atendimento para o setor responsável de trocas. "
                "Antes de encaminhar, preciso confirmar alguns dados com você:"
                if not collected_lines
                else "Anotei os dados que você já enviou. Para concluir o encaminhamento ao setor de trocas, só falta confirmar:"
            )
            collected_block = (
                "\n\nDados já informados:\n" + "\n".join(collected_lines)
                if collected_lines
                else ""
            )
            missing_block = "\n".join(f"- {item}" for item in missing)
            reminder = (
                "Se quiser, você também pode enviar uma foto do produto, informar o melhor dia/horário "
                "para ir até a loja ou acrescentar uma observação sobre o defeito.\n"
                "Lembrando que, para a perícia presencial, é necessário levar o produto até a loja na embalagem original, "
                "sem marcas de uso, junto com a nota fiscal."
            )
            reply = f"{intro}{collected_block}\n\n{missing_block}\n\n{reminder}"

            extracted = dict(state.get("extracted_entities") or {})
            extracted["exchange_in_progress"] = True
            extracted["exchange_draft"] = draft
            return {
                "assigned_agent": "exchange",
                "agent_trace": next_trace(state, "exchange"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "final_response": reply,
                "execution_status": "completed",
            }

        # Todos os dados obrigatorios coletados -> registra troca e notifica responsaveis pelo estoque
        observation = draft.get("observation") or "Solicitação de troca para perícia presencial na loja"
        extra_notes_parts = [observation]
        if draft.get("preferred_schedule"):
            extra_notes_parts.append(f"Horário combinado: {draft['preferred_schedule']}")
        if draft.get("photo_received"):
            photo_info = f" ({draft['photo_summary']})" if draft.get("photo_summary") else ""
            extra_notes_parts.append(f"Foto do produto anexada{photo_info}")
        combined_notes = " | ".join(extra_notes_parts)

        ex_res = execute_authorized_tool(
            agent_name="exchange",
            tool_name="register_exchange_request",
            tool_args={
                "reason": "Solicitação de troca — Perícia na loja",
                "defect_description": observation,
                "order_number": draft["order_number"],
                "customer_name": draft["customer_name"],
                "payment_method": draft["payment_method"],
                "product_id": draft.get("product_id"),
                "product_description": draft.get("product_description"),
                "notes": combined_notes,
            },
            ctx=runtime.tool_ctx,
        )
        new_tools.append(ex_res)

        if ex_res.get("ok"):
            edata = ex_res["data"]
            stock_alert = build_stock_exchange_message(
                customer_name=draft["customer_name"],
                product_label=edata.get("product_description") or "produto informado no pedido",
                order_number=draft["order_number"],
                payment_method=draft["payment_method"],
                defect_description=observation,
                protocol=edata["protocol"],
                preferred_schedule=draft.get("preferred_schedule"),
                has_photo=bool(draft.get("photo_received")),
            )
            dispatch_staff_notification(
                department="estoque",
                event_type="exchange",
                message=stock_alert,
                reference_code=edata["protocol"],
            )

            obs_line = (
                f"\nObservação registrada: {draft['observation']}"
                if draft.get("observation")
                else ""
            )
            sched_line = (
                f"\nDia/horário para troca: {draft['preferred_schedule']}"
                if draft.get("preferred_schedule")
                else ""
            )
            photo_line = "\nFoto do produto: anexada ao protocolo" if draft.get("photo_received") else ""
            prod_line = (
                f"\nProduto: {edata['product_description']}"
                if edata.get("product_description")
                else ""
            )
            draft_reply = (
                f"Perfeito, {draft['customer_name']}. Sua solicitação de troca foi registrada sob o protocolo {edata['protocol']} "
                "e encaminhada para o setor responsável de trocas e para a equipe do estoque.\n\n"
                f"Número do pedido: {draft['order_number']}\n"
                f"Nome do cliente: {draft['customer_name']}\n"
                f"Forma de pagamento: {draft['payment_method']}"
                f"{prod_line}{sched_line}{photo_line}{obs_line}\n\n"
                "Orientação importante: leve o produto até a loja na embalagem original, sem marcas de uso, "
                "para a perícia do produto. Os responsáveis pelo estoque e o setor de trocas já foram avisados "
                "e estarão aguardando você com o número do pedido, a nota fiscal, o nome do cliente, a forma de pagamento "
                "e o produto na embalagem tudo certinho."
            )
            extracted = dict(state.get("extracted_entities") or {})
            extracted["exchange_in_progress"] = False
            extracted["exchange_draft"] = {}
            return {
                "assigned_agent": "exchange",
                "agent_trace": next_trace(state, "exchange"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "requires_human_handoff": True,
                "handoff_reason": stock_alert[:200],
                "handoff_priority": "medium",
                "final_response": draft_reply,
                "execution_status": "running",
            }

        reply = f"Não foi possível registrar a solicitação de troca no momento: {ex_res.get('error')}."
        return {
            "assigned_agent": "exchange",
            "agent_trace": next_trace(state, "exchange"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "final_response": reply,
            "execution_status": "completed",
        }

    return exchange_node
