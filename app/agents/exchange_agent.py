"""Agente de trocas: coleta numero do pedido, nome, pagamento, orienta pericia e encaminha ao setor."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_json_fields_with_llm,
    extract_payment_method,
    extract_phone,
    extract_product_search_term,
    extract_sku,
    humanize_agent_reply,
    next_trace,
)
from app.agents.state import AgentRuntime, AgentState
from app.timezone_utils import format_brasilia_clock_context, validate_store_visit_schedule_brasilia
from app.tools.registry import execute_authorized_tool

EXCHANGE_SYSTEM_PROMPT = (
    "Você é o Agente de Trocas da ALPHATRIX. Valide primeiro se o pedido existe, está confirmado/pago e pertence ao comprador "
    "usando verify_exchange_order; só então colete e confirme dados faltantes (número do pedido, nome do cliente, telefone/WhatsApp, "
    "forma de pagamento, produto, motivo da troca e dia/horário em Brasília) e oriente levar na embalagem original com nota fiscal para perícia técnica na loja. Sem emojis e sem markdown."
)

_SCHEDULE_RE = re.compile(
    r"("
    r"(?:dia\s+\d{1,2}/\d{1,2}(?:/\d{2,4})?|amanh[ãa]|hoje|"
    r"(?:segunda|ter[çc]a|quarta|quinta|sexta|s[áa]bado)(?:\s*-?\s*feira)?|\b20\d{2}-\d{2}-\d{2}\b)"
    r"(?:\s*(?:[àa]s|as|de|pela)?\s*(?:\d{1,2}(?::\d{2}|h\d{0,2}|\s*horas?)|manh[ãa]|tarde|noite))?"
    r"|(?:[àa]s|as)?\s*\b(?:0?[89]|1\d|2[0-3])(?::[0-5]\d|h\d{0,2}|\s*horas)\b"
    r")",
    re.IGNORECASE,
)

_ORDER_NUM_RE = re.compile(
    r"(?:pedido\s*(?:n[º°o]?|numero|número)?\s*[:#-]?\s*([A-Z0-9-]{3,32}))|"
    r"\b(AKI-\d{8}-[A-Z0-9]{4,8})\b|"
    r"#([A-Z0-9-]{3,24})",
    re.IGNORECASE,
)

_NAME_RE = re.compile(
    r"(?:meu nome [ée]|me chamo|nome(?:\s+do\s+cliente)?\s*[:\-]?|cliente\s*[:\-]|sou\s+(?:o|a)\s+)"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){0,3})",
    re.IGNORECASE,
)

_EXCHANGE_GENERIC_START_RE = re.compile(
    r"^\s*(?:oi|ol[áa]|bom dia|boa tarde|boa noite)?\s*[,!]?\s*"
    r"(?:eu\s+)?(?:quero|queria|gostaria\s+de|preciso|desejo)\s+(?:solicitar\s+)?(?:uma\s+)?troca(?:\s+de\s+(?:um\s+)?produto)?[.!?\s]*$",
    re.IGNORECASE,
)

_REASON_CUES = (
    "defeito", "quebr", "avaria", "risco", "nao liga", "não liga",
    "nao funciona", "não funciona", "nao esquenta", "não esquenta",
    "parou", "trinc", "vaz", "barulho", "errad", "veio", "faltando",
    "danific", "problema", "estrag", "motivo", "mancha", "nao carrega", "não carrega",
)

_EXPLICIT_PRODUCT_RE = re.compile(
    r"(?:produto\s*(?:para troca|trocado|solicitado)?\s*[:\-]\s*)([^,\n;]{3,80})",
    re.IGNORECASE,
)

_EXPLICIT_REASON_RE = re.compile(
    r"(?:motivo(?:\s+da\s+troca)?\s*[:\-]\s*)([^,\n;]{4,180})",
    re.IGNORECASE,
)


def _extract_order_number(text: str) -> str | None:
    m = _ORDER_NUM_RE.search(text)
    if m:
        raw = m.group(1) or m.group(2) or m.group(3)
        if raw and any(ch.isdigit() for ch in raw):
            return raw.strip().upper()
    # Evita confundir horario (ex: 14:00) ou telefone com pedido; captura tambem AKI-/PED-
    scrubbed = re.sub(r"\b\d{1,2}[:h]\d{0,2}\b", " ", text, flags=re.IGNORECASE)
    nums = re.findall(r"\b(?:AKI|PED)-[A-Z0-9-]{4,24}\b|\b\d{4,7}\b", scrubbed, re.IGNORECASE)
    if nums:
        return nums[0].upper()
    return None


_NON_NAME_WORDS = {
    "quero", "preciso", "trocar", "troca", "pedido", "numero", "número", "pagamento",
    "forma", "paguei", "pix", "cartao", "cartão", "credito", "crédito", "debito",
    "débito", "dinheiro", "boleto", "produto", "defeito", "nota", "fiscal", "loja",
    "telefone", "whatsapp", "celular", "fone", "nome", "cliente", "motivo", "horario",
    "horário", "amanha", "amanhã", "hoje", "cafeteira", "chaleira", "garrafa",
    "caixa", "luminaria", "difusor",
}


def _extract_customer_name(text: str) -> str | None:
    m = _NAME_RE.search(text)
    if m:
        candidate = re.split(
            r"[,;\n]|\b(?:paguei|pagamento|pedido|via|no|na|com|por|da|do|porque|telefone|whats(?:app)?|celular)\b",
            m.group(1).strip(),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ,.-")
        words = [w for w in candidate.split() if w.lower() not in {"nome", "cliente", "meu"}]
        if words and not any(w.lower() in _NON_NAME_WORDS for w in words):
            return " ".join(words).title()

    # Fallback para respostas separadas por virgula ou linha (ex.: "Nome Luiz, 1199999999, PIX")
    for part in re.split(r"[,;\n]+", text):
        cleaned = re.sub(r"^(?:nome(?:\s+do\s+cliente)?|cliente)\s*[:\-]?\s*", "", part.strip(), flags=re.IGNORECASE).strip(" .:-")
        words = cleaned.split()
        if 1 <= len(words) <= 4 and all(w.isalpha() for w in words):
            if len(words) == 1 and not re.match(r"^(?:nome|cliente|meu)\b", part.strip(), re.IGNORECASE):
                continue
            if not any(w.lower() in _NON_NAME_WORDS for w in words):
                return " ".join(words).title()
    return None


def _extract_preferred_schedule(text: str) -> str | None:
    m = _SCHEDULE_RE.search(text)
    if not m:
        return None
    val = m.group(1).strip(" ,.-")
    return val if len(val) >= 2 else None


def _extract_exchange_reason(text: str) -> str | None:
    if _EXCHANGE_GENERIC_START_RE.match(text or ""):
        return None
    exp = _EXPLICIT_REASON_RE.search(text or "")
    if exp:
        return exp.group(1).strip()
    lower = (text or "").lower()
    if any(kw in lower for kw in _REASON_CUES):
        return text.strip()[:240]
    return None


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
        found_phone = extract_phone(message) or recent_entities.get("whatsapp_sender_phone")
        found_payment = extract_payment_method(message)
        found_schedule = _extract_preferred_schedule(message)

        if found_order:
            draft["order_number"] = found_order
        if found_name:
            draft["customer_name"] = found_name
        if found_phone:
            draft["customer_phone"] = str(found_phone)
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

        # Tenta identificar produto solicitado para troca e o motivo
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
        elif not draft.get("product_description"):
            exp_prod = _EXPLICIT_PRODUCT_RE.search(message)
            if exp_prod:
                draft["product_description"] = exp_prod.group(1).strip()[:120]
            else:
                ignored_generic = {
                    "quero", "queria", "gostaria", "preciso", "trocar", "troca", "solicitar",
                    "pedido", "defeito", "pix", "nome", "cliente", "pagamento", "paguei",
                    "forma", "numero", "número", "amanhã", "amanha", "hoje", "debito", "débito",
                    "credito", "crédito", "cartao", "cartão", "dinheiro", "boleto", "motivo",
                    "produto", "comprei", "veio", "com", "para", "posso", "aqui", "loja",
                    "telefone", "whatsapp", "celular", "hora", "horas", "horario", "horário",
                    "segunda", "terca", "terça", "quarta", "quinta", "sexta", "sabado", "sábado",
                    "parou", "funciona", "esquenta", "liga", "quebrou", "quebrado", "avaria",
                }
                tokens = re.findall(r"[A-Za-zÀ-ÿ0-9-]+", message)
                cand_terms = [
                    tok
                    for tok in tokens
                    if len(tok) >= 4 and tok.lower() not in ignored_generic and not tok.isdigit()
                ]
                for cand in cand_terms[:4]:
                    s_res = execute_authorized_tool(
                        agent_name="exchange",
                        tool_name="search_products",
                        tool_args={"query": cand, "limit": 1},
                        ctx=runtime.tool_ctx,
                    )
                    new_tools.append(s_res)
                    items = s_res.get("data", {}).get("items", []) if s_res.get("ok") else []
                    if items:
                        draft["product_id"] = items[0]["id"]
                        draft["product_description"] = f"{items[0]['name']} ({items[0]['sku']})"
                        break

        found_reason = _extract_exchange_reason(message)
        if found_reason and not draft.get("observation"):
            draft["observation"] = found_reason

        # Se algum dos 7 campos obrigatorios faltar, usa Gemini para extracao conversacional
        required_keys = (
            "order_number",
            "customer_name",
            "customer_phone",
            "payment_method",
            "product_description",
            "observation",
            "preferred_schedule",
        )
        if runtime.llm is not None and not all(draft.get(k) for k in required_keys):
            llm_fields = extract_json_fields_with_llm(
                runtime=runtime,
                extraction_goal=(
                    "Extraia os dados informados pelo cliente para solicitação de troca de produto. "
                    f"{format_brasilia_clock_context()}"
                ),
                state=state,
                schema_hint=(
                    '{"order_number": "codigo ou numero do pedido ou null", '
                    '"customer_name": "apenas o nome do cliente (sem palavra Nome) ou null", '
                    '"customer_phone": "telefone/whatsapp com DDD ou null", '
                    '"payment_method": "PIX, Cartão de Crédito, Cartão de Débito, Dinheiro ou Boleto ou null", '
                    '"product_description": "qual produto o cliente quer trocar ou null", '
                    '"defect_observation": "motivo/defeito relatado para a troca ou null", '
                    '"preferred_schedule": "dia e horario para levar a loja em Brasilia ou null"}'
                ),
                include_history=bool(recent_entities.get("exchange_in_progress")),
            )
            if not draft.get("order_number") and llm_fields.get("order_number"):
                raw_ord = str(llm_fields["order_number"]).strip()
                if any(ch.isdigit() for ch in raw_ord) and len(raw_ord) <= 32:
                    draft["order_number"] = raw_ord.upper()
            if not draft.get("customer_name") and llm_fields.get("customer_name"):
                cand_name = re.sub(
                    r"^(?:nome(?:\s+do\s+cliente)?|cliente)\s*[:\-]?\s*",
                    "",
                    str(llm_fields["customer_name"]).strip(),
                    flags=re.IGNORECASE,
                ).strip()
                if (
                    cand_name
                    and 2 <= len(cand_name) <= 80
                    and cand_name.lower() not in _NON_NAME_WORDS
                    and not any(ch.isdigit() for ch in cand_name)
                ):
                    draft["customer_name"] = cand_name.title()
            if not draft.get("customer_phone") and llm_fields.get("customer_phone"):
                digits = re.sub(r"\D", "", str(llm_fields["customer_phone"]))
                if 8 <= len(digits) <= 15:
                    draft["customer_phone"] = str(llm_fields["customer_phone"]).strip()
            if not draft.get("payment_method") and llm_fields.get("payment_method"):
                norm_pay = extract_payment_method(str(llm_fields["payment_method"]))
                draft["payment_method"] = norm_pay or str(llm_fields["payment_method"]).strip()
            if not draft.get("product_description") and llm_fields.get("product_description"):
                p_txt = str(llm_fields["product_description"]).strip()[:120]
                if p_txt and p_txt.lower() not in {"produto", "produto informado no pedido", "um produto"}:
                    draft["product_description"] = p_txt
            if not draft.get("observation") and llm_fields.get("defect_observation"):
                d_txt = str(llm_fields["defect_observation"]).strip()[:240]
                if d_txt and not _EXCHANGE_GENERIC_START_RE.match(d_txt):
                    draft["observation"] = d_txt
            if not draft.get("preferred_schedule") and llm_fields.get("preferred_schedule"):
                draft["preferred_schedule"] = str(llm_fields["preferred_schedule"]).strip()[:80]

        schedule_notice: str | None = None
        if draft.get("preferred_schedule"):
            valid_sched, sched_err = validate_store_visit_schedule_brasilia(str(draft["preferred_schedule"]))
            if not valid_sched:
                draft.pop("preferred_schedule", None)
                schedule_notice = sched_err

        # Reconhece e valida a compra real assim que o cliente informa o pedido ou dados do comprador
        if draft.get("order_number"):
            ver_res = execute_authorized_tool(
                agent_name="exchange",
                tool_name="verify_exchange_order",
                tool_args={
                    "order_number": str(draft["order_number"]),
                    "customer_name": draft.get("customer_name"),
                    "customer_phone": draft.get("customer_phone"),
                    "product_id": draft.get("product_id"),
                    "product_description": draft.get("product_description"),
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(ver_res)
            if not ver_res.get("ok"):
                err_details = ver_res.get("details") or {}
                v_code = str(err_details.get("verification_error") or "")
                err_msg = str(ver_res.get("error") or "Não foi possível validar sua compra para troca.")
                if v_code in {"order_not_found", "order_not_eligible"}:
                    draft.pop("order_number", None)
                    draft.pop("order_id", None)
                elif v_code in {"buyer_phone_mismatch", "buyer_name_mismatch", "buyer_identity_mismatch"}:
                    if v_code == "buyer_phone_mismatch":
                        draft.pop("customer_phone", None)
                    elif v_code == "buyer_name_mismatch":
                        draft.pop("customer_name", None)
                    else:
                        draft.pop("customer_name", None)
                        draft.pop("customer_phone", None)
                elif v_code == "product_not_in_order":
                    draft.pop("product_id", None)
                    draft.pop("product_description", None)

                extracted = dict(state.get("extracted_entities") or {})
                extracted["exchange_in_progress"] = True
                extracted["exchange_draft"] = draft
                reply = humanize_agent_reply(
                    agent_name="exchange",
                    role_instruction=(
                        "Você é o atendente do setor de trocas da ALPHATRIX.\n"
                        f"Explique em no máximo 2 linhas claras que não foi possível validar a compra pelos dados informados: {err_msg} "
                        "Peça o dado correto da compra real para continuar."
                    ),
                    state=state,
                    runtime=runtime,
                    fallback_reply=err_msg,
                )
                return {
                    "assigned_agent": "exchange",
                    "agent_trace": next_trace(state, "exchange"),
                    "iteration_count": iteration,
                    "tool_results": existing_tools + new_tools,
                    "extracted_entities": extracted,
                    "final_response": reply,
                    "execution_status": "completed",
                }
            verified_order = ver_res["data"]
            draft["order_id"] = verified_order["order_id"]
            draft["order_number"] = verified_order["order_number"]
            if verified_order.get("product_id"):
                draft["product_id"] = verified_order["product_id"]
            if verified_order.get("product_description"):
                draft["product_description"] = verified_order["product_description"]

        missing: list[str] = []
        if not draft.get("order_number"):
            missing.append("Número do pedido")
        if not draft.get("customer_name"):
            missing.append("Nome do cliente")
        if not draft.get("customer_phone"):
            missing.append("Telefone / WhatsApp com DDD")
        if not draft.get("payment_method"):
            missing.append("Forma de pagamento utilizada (ex.: PIX, Cartão de Crédito, Débito ou Dinheiro)")
        if not draft.get("product_description"):
            missing.append("Qual produto deseja trocar")
        if not draft.get("observation"):
            missing.append("Motivo da troca ou defeito apresentado")
        if not draft.get("preferred_schedule"):
            missing.append("Dia e horário que pretende ir até a loja (horário de Brasília)")

        # Enquanto faltar algum dos 7 dados obrigatorios, coleta antes de finalizar e encaminhar
        if missing:
            collected_lines: list[str] = []
            if draft.get("order_number"):
                collected_lines.append(f"Número do pedido: {draft['order_number']}")
            if draft.get("customer_name"):
                collected_lines.append(f"Nome do cliente: {draft['customer_name']}")
            if draft.get("customer_phone"):
                collected_lines.append(f"Telefone: {draft['customer_phone']}")
            if draft.get("payment_method"):
                collected_lines.append(f"Forma de pagamento: {draft['payment_method']}")
            if draft.get("product_description"):
                collected_lines.append(f"Produto: {draft['product_description']}")
            if draft.get("observation"):
                collected_lines.append(f"Motivo: {draft['observation']}")
            if draft.get("preferred_schedule"):
                collected_lines.append(f"Horário na loja (Brasília): {draft['preferred_schedule']}")
            if draft.get("photo_received"):
                collected_lines.append("Foto do produto: anexada com sucesso")

            intro = (
                schedule_notice
                if schedule_notice
                else (
                    "Para encaminhar sua troca, me envie em uma mensagem:"
                    if not collected_lines
                    else "Anotado! Para finalizar e encaminhar sua troca, só falta:"
                )
            )
            missing_inline = ", ".join(missing)
            photo_status = "Foto do produto: anexada. " if draft.get("photo_received") else ""
            reminder = (
                f"{photo_status}Se puder, envie foto do produto. Na loja, leve na embalagem original com nota fiscal para perícia."
                if not draft.get("photo_received")
                else f"{photo_status}Na loja, leve na embalagem original com nota fiscal para perícia."
            )
            fallback_reply = f"{intro} {missing_inline}.\n{reminder}"
            reply = humanize_agent_reply(
                agent_name="exchange",
                role_instruction=(
                    "Você é o atendente do setor de trocas da loja ALPHATRIX respondendo em NO MÁXIMO 3 linhas curtas.\n"
                    f"Dados que AINDA FALTAM: {missing}.\n"
                    + (f"Aviso de horário de Brasília fora do expediente: {schedule_notice}\n" if schedule_notice else "")
                    + "Peça apenas o que falta numa frase direta e lembre rapidamente: levar na embalagem original com nota fiscal para perícia."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=fallback_reply,
            )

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
                "order_id": draft.get("order_id"),
                "order_number": draft["order_number"],
                "customer_name": draft["customer_name"],
                "customer_phone": draft["customer_phone"],
                "payment_method": draft["payment_method"],
                "preferred_schedule": draft.get("preferred_schedule"),
                "has_photo": bool(draft.get("photo_received")),
                "product_id": draft.get("product_id"),
                "product_description": draft.get("product_description"),
                "notes": combined_notes,
            },
            ctx=runtime.tool_ctx,
        )
        new_tools.append(ex_res)

        if ex_res.get("ok"):
            edata = ex_res["data"]
            staff_notif = edata.get("staff_notification") or {}
            wuzapi_sent_count = int(staff_notif.get("wuzapi_sent_count") or 0)
            sched_suffix = f" | {draft['preferred_schedule']}" if draft.get("preferred_schedule") else ""
            handoff_reason = (
                f"Troca {edata['protocol']} | {draft['customer_name']} ({draft['customer_phone']}) "
                f"| Pedido {draft['order_number']} | {draft['payment_method']}{sched_suffix}"
            )[:200]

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
            channel_status = (
                "enviada no WhatsApp para o setor de trocas e estoque."
                if wuzapi_sent_count > 0
                else "encaminhada para o setor de trocas e estoque."
            )
            draft_reply = (
                f"Troca {edata['protocol']} registrada e {channel_status}\n"
                f"Pedido: {draft['order_number']} | Cliente: {draft['customer_name']} ({draft['customer_phone']}) | Pagamento: {draft['payment_method']}"
                f"{prod_line}{sched_line}{photo_line}{obs_line}\n"
                "Leve na embalagem original com a nota fiscal para perícia técnica na loja."
            )
            final_text = humanize_agent_reply(
                agent_name="exchange",
                role_instruction=(
                    "Você é o atendente do setor de trocas da loja ALPHATRIX confirmando a troca em NO MÁXIMO 3 linhas curtas.\n"
                    f"wuzapi_sent_count={wuzapi_sent_count} (só cite WhatsApp enviado à equipe se wuzapi_sent_count > 0).\n"
                    "Confirme protocolo, horário na loja e avise: levar embalagem original com nota fiscal para perícia."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=draft_reply,
                required_tokens=[edata["protocol"]],
            )
            extracted = dict(state.get("extracted_entities") or {})
            extracted["exchange_in_progress"] = False
            extracted["exchange_draft"] = {}
            extracted["last_completed_workflow"] = "exchange"
            return {
                "assigned_agent": "exchange",
                "agent_trace": next_trace(state, "exchange"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "requires_human_handoff": True,
                "handoff_reason": handoff_reason,
                "handoff_priority": "medium",
                "final_response": final_text,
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
