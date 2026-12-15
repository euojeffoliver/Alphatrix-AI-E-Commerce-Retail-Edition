"""Agente comercial: busca de produtos, precos, upsell/down-sell, carrinho e reservas."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_json_fields_with_llm,
    extract_payment_method,
    extract_phone,
    extract_product_search_term,
    extract_quantity,
    extract_sku,
    humanize_agent_reply,
    next_trace,
    run_llm_tool_loop,
)
from app.agents.state import AgentRuntime, AgentState
from app.tools.registry import execute_authorized_tool

_RESERVATION_NAME_RE = re.compile(
    r"(?:meu nome [ée]|me chamo|em nome de|nome\s*[:\-])\s*"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){0,3})",
    re.IGNORECASE,
)

_RESERVATION_NON_NAME_WORDS = {
    "retirada", "retirar", "loja", "mim", "hoje", "amanha", "amanhã", "quero", "reservar",
    "reserva", "segurar", "pix", "cartao", "cartão", "credito", "crédito", "debito",
    "débito", "dinheiro", "boleto", "pagamento", "telefone", "whatsapp", "celular",
    "cafeteira", "chaleira", "garrafa", "panela", "caçarola", "cacarola", "caixa",
    "fone", "luminaria", "luminária", "difusor", "filtro", "unidade", "unidades",
}


def _extract_reservation_customer_name(
    message: str, runtime: AgentRuntime, *, allow_comma_fallback: bool = False
) -> str | None:
    if runtime.tool_ctx.user is not None and runtime.tool_ctx.user.full_name:
        return runtime.tool_ctx.user.full_name
    m = _RESERVATION_NAME_RE.search(message)
    if m:
        candidate = re.split(
            r"\b(?:telefone|tel|whats(?:app)?|celular|pix|cart[ãa]o|dinheiro|boleto|pagar|pagamento|para)\b",
            m.group(1).strip(),
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip(" ,.-")
        lower = candidate.lower()
        if candidate and not any(w in _RESERVATION_NON_NAME_WORDS for w in lower.split()):
            return candidate.title()
    if allow_comma_fallback:
        for part in re.split(r"[,;\n]+", message):
            cleaned = part.strip(" .:-")
            words = cleaned.split()
            if 2 <= len(words) <= 4 and all(w.isalpha() for w in words):
                if not any(w.lower() in _RESERVATION_NON_NAME_WORDS for w in words):
                    return " ".join(words).title()
    return None

SALES_SYSTEM_PROMPT = (
    "Você é um atendente comercial simpático, atencioso e natural da loja AKITEM.\n"
    "Como atender:\n"
    "1. Converse de forma humana e leve como um vendedor presencial solícito, sem soar robótico.\n"
    "2. Para consultas de produtos, chame primeiro search_products / get_product_details / check_inventory.\n"
    "3. Se search_products não encontrar o item na vitrine online, chame OBRIGATORIAMENTE "
    "search_knowledge_base(query=<produto>, k=6) para verificar o catálogo completo da loja antes de responder.\n"
    "4. Quando apresentar produtos, organize de forma limpa, sem emojis e sem caracteres especiais:\n"
    "   Nome do Produto\n"
    "   Especificações: principais detalhes de forma breve\n"
    "   Preço: R$ XX,XX\n"
    "   Estoque: Disponível (X unidades) ou Esgotado\n"
    "5. QUANDO O CLIENTE PEDIR PARA ADICIONAR NO CARRINHO:\n"
    "   - Se o produto existir na vitrine online (product_id encontrado via search_products), "
    "chame add_to_cart(product_id=..., quantity=...) imediatamente!\n"
    "   - Confirme o item adicionado, informe o subtotal/total e oriente em 2 linhas como finalizar a compra: "
    "clique em Carrinho no topo da página, confira os itens, clique em Finalizar Compra, faça login ou cadastro "
    "rápido e escolha a forma de pagamento.\n"
    "   - Se o item existir apenas no catálogo da loja física (não cadastrado na vitrine online), informe com "
    "gentileza que ele pode ser reservado para retirada na loja física normalmente.\n"
    "6. QUANDO O CLIENTE DISSER QUE QUER RESERVAR:\n"
    "   - Antes de finalizar a reserva, garanta que você tenha: nome completo do cliente, telefone/WhatsApp com DDD e forma de pagamento prevista para a retirada (PIX, Cartão ou Dinheiro).\n"
    "   - Se algum desses dados faltar, peça de forma natural e gentil antes de chamar create_reservation.\n"
    "   - Com tudo confirmado e product_id encontrado, chame create_reservation(product_id=..., quantity=..., customer_name=..., customer_phone=..., payment_method=...).\n"
    "   - Só afirme que o aviso já foi enviado no WhatsApp ao responsável de vendas se o campo staff_notification.wuzapi_sent_count no retorno for maior que 0; caso contrário, informe que a reserva foi registrada para a equipe separar o produto.\n"
    "   - Diga claramente que ele pode reservar para retirar e pagar na loja normalmente (com validade de 24 horas) "
    "ou, se preferir comprar pelo site, pode pedir para adicionar no carrinho.\n"
    "7. DOWN-SELL COMERCIAL: Se o produto estiver esgotado, OU se o cliente recusar, achar caro, "
    "hesitar ou tentar encerrar a conversa sem comprar/reservar, chame recommend_products("
    "product_id=<id_do_produto>, strategy='downsell', max_results=2) e ofereça até 2 opções parecidas "
    "em estoque com PREÇO MENOR.\n"
    "8. COMPORTAMENTO NATURAL: Nunca force venda se o cliente apenas mandou 'bom dia', 'feliz natal', "
    "figurinhas ou uma saudação casual. Responda educadamente como um atendente humano.\n"
    "9. Texto curto, organizado, humanizado, SEM emojis e SEM símbolos de markdown."
)


def _format_specs_inline(specs: dict[str, Any] | None) -> str:
    if not specs or not isinstance(specs, dict):
        return "Uso diário prático e resistente"
    parts = [f"{str(k).replace('_', ' ')}: {v}" for k, v in list(specs.items())[:3]]
    return ", ".join(parts) if parts else "Uso diário prático e resistente"


def format_downsell_proposal(
    *,
    reference_name: str | None,
    reference_price: str | None,
    alternatives: list[dict[str, Any]],
    trigger: str = "objection",
) -> str:
    """Monta proposta curta, limpa e humanizada de down-sell (sem emojis ou markdown)."""
    if not alternatives:
        return (
            "Tudo bem, sem problemas. Se precisar de outro produto ou quiser conferir "
            "outras ofertas da AKITEM depois, estou por aqui para ajudar."
        )

    ref_label = reference_name or "o item que você consultou"
    price_hint = f" (R$ {str(reference_price).replace('.', ',')})" if reference_price else ""

    if trigger == "inactivity":
        intro = (
            f"Vi que você deu uma olhada em {ref_label}{price_hint}. "
            "Se preferir uma opção parecida com um valor mais em conta, separei esta alternativa disponível agora:"
        )
    else:
        intro = (
            f"Entendo perfeitamente. Antes de encerrar, se quiser uma opção parecida com {ref_label}{price_hint} "
            "por um preço menor, temos disponível agora:"
        )

    blocks: list[str] = []
    for alt in alternatives[:2]:
        specs_str = _format_specs_inline(alt.get("specifications") or alt.get("specifications_json"))
        price_br = str(alt.get("price", "0.00")).replace(".", ",")
        stock_qty = int((alt.get("inventory") or {}).get("sellable_quantity", 0))
        blocks.append(
            f"{alt['name']}\n"
            f"Especificações: {specs_str}\n"
            f"Preço: R$ {price_br}\n"
            f"Estoque: Disponível ({stock_qty} unidades)"
        )

    closing = (
        "Se alguma dessas opções fizer sentido para você, posso adicionar ao carrinho "
        "ou reservar para retirada na loja."
    )
    return intro + "\n\n" + "\n\n".join(blocks) + "\n\n" + closing


def _handle_reservation_turn(
    *,
    state: AgentState,
    runtime: AgentRuntime,
    iteration: int,
    existing_tools: list[dict[str, Any]],
    existing_rag: list[dict[str, Any]],
    recent_entities: dict[str, Any],
) -> dict[str, Any]:
    """Gerencia reserva multi-turno com extracao natural, estoque real e aviso ao vendedor no WhatsApp."""
    message = state.get("current_message", "").strip()
    new_tools: list[dict[str, Any]] = []
    resv_draft: dict[str, Any] = dict(recent_entities.get("reservation_draft") or {})

    sku = extract_sku(message)
    matched_product: dict[str, Any] | None = None
    if sku:
        det = execute_authorized_tool(
            agent_name="sales",
            tool_name="get_product_details",
            tool_args={"identifier": sku},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(det)
        if det.get("ok"):
            matched_product = det["data"]
    elif recent_entities.get("reservation_in_progress") and (
        resv_draft.get("product_id") or recent_entities.get("last_product_id")
    ):
        ref_pid = int(resv_draft.get("product_id") or recent_entities["last_product_id"])
        det = execute_authorized_tool(
            agent_name="sales",
            tool_name="get_product_details",
            tool_args={"identifier": str(ref_pid)},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(det)
        if det.get("ok"):
            matched_product = det["data"]
    else:
        term = extract_product_search_term(message)
        if term:
            srch = execute_authorized_tool(
                agent_name="sales",
                tool_name="search_products",
                tool_args={"query": term, "limit": 5},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(srch)
            items = srch.get("data", {}).get("items", []) if srch.get("ok") else []
            if items:
                matched_product = items[0]
        if matched_product is None and recent_entities.get("last_product_id"):
            det = execute_authorized_tool(
                agent_name="sales",
                tool_name="get_product_details",
                tool_args={"identifier": str(recent_entities["last_product_id"])},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(det)
            if det.get("ok"):
                matched_product = det["data"]

    if matched_product is None:
        fallback_ask = (
            "Com certeza posso reservar para você retirar e pagar na loja. "
            "Qual produto da AKITEM você gostaria de reservar?"
        )
        reply = humanize_agent_reply(
            agent_name="sales",
            role_instruction=(
                "O cliente quer fazer uma reserva para retirada na loja, mas o produto ainda não foi identificado. "
                "Pergunte de forma simpática e direta qual produto ou código ele quer reservar."
            ),
            state=state,
            runtime=runtime,
            fallback_reply=fallback_ask,
        )
        extracted = dict(state.get("extracted_entities") or {})
        extracted["reservation_in_progress"] = True
        extracted["reservation_draft"] = resv_draft
        return {
            "assigned_agent": "sales",
            "agent_trace": next_trace(state, "sales"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "rag_context": existing_rag,
            "extracted_entities": extracted,
            "cart_token": runtime.tool_ctx.cart_token,
            "final_response": reply,
            "execution_status": "completed",
        }

    inv_res = execute_authorized_tool(
        agent_name="sales",
        tool_name="check_inventory",
        tool_args={"product_id": matched_product["id"]},
        ctx=runtime.tool_ctx,
    )
    new_tools.append(inv_res)
    inv = inv_res.get("data", {})
    sellable = int(inv.get("sellable_quantity", 0))

    if sellable <= 0:
        downsell_res = execute_authorized_tool(
            agent_name="sales",
            tool_name="recommend_products",
            tool_args={"product_id": matched_product["id"], "strategy": "downsell", "max_results": 2},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(downsell_res)
        alts = downsell_res.get("data", {}).get("recommendations", [])[:2]
        alt_lines = [
            f"{idx}. {a['name']} ({a['sku']}) — R$ {a['price']} ({a['inventory']['sellable_quantity']} un. em estoque)"
            for idx, a in enumerate(alts, start=1)
        ]
        fallback_oos = (
            f"No momento o produto {matched_product['name']} ({matched_product['sku']}) "
            "está indisponível no estoque operacional.\n"
            "Preparei até 2 alternativas disponíveis com valor mais acessível para você:\n"
            + ("\n".join(alt_lines) if alt_lines else "Nenhuma alternativa disponível no momento.")
            + "\nDeseja reservar ou adicionar alguma dessas opções ao carrinho?"
        )
        reply = humanize_agent_reply(
            agent_name="sales",
            role_instruction=(
                "Informe com educação que o produto pedido está sem estoque no momento e sugira as alternativas mais baratas listadas."
            ),
            state=state,
            runtime=runtime,
            fallback_reply=fallback_oos,
        )
        return {
            "assigned_agent": "sales",
            "agent_trace": next_trace(state, "sales"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "rag_context": existing_rag,
            "extracted_entities": {"reservation_in_progress": False, "reservation_draft": {}},
            "cart_token": runtime.tool_ctx.cart_token,
            "final_response": reply,
            "execution_status": "completed",
        }

    resv_draft["product_id"] = matched_product["id"]
    resv_draft["product_name"] = matched_product["name"]
    resv_draft["product_sku"] = matched_product["sku"]
    resv_draft["quantity"] = extract_quantity(message, default=int(resv_draft.get("quantity") or 1))

    found_name = _extract_reservation_customer_name(
        message,
        runtime,
        allow_comma_fallback=bool(recent_entities.get("reservation_in_progress")),
    )
    found_phone = extract_phone(message) or recent_entities.get("whatsapp_sender_phone")
    found_payment = extract_payment_method(message)

    if found_name:
        resv_draft["customer_name"] = found_name
    if found_phone and not resv_draft.get("customer_phone"):
        resv_draft["customer_phone"] = str(found_phone)
    if found_payment:
        resv_draft["payment_method"] = found_payment

    if runtime.llm is not None and not all(
        resv_draft.get(k) for k in ("customer_name", "customer_phone", "payment_method")
    ):
        llm_fields = extract_json_fields_with_llm(
            runtime=runtime,
            extraction_goal="Extraia dados informados pelo cliente para concluir uma reserva de produto.",
            state=state,
            schema_hint=(
                '{"customer_name": "nome completo ou nome informado ou null", '
                '"customer_phone": "telefone/whatsapp com DDD ou null", '
                '"payment_method": "PIX, Cartão de Crédito, Cartão de Débito, Dinheiro ou Boleto ou null", '
                '"quantity": "inteiro se informado ou null"}'
            ),
            include_history=bool(recent_entities.get("reservation_in_progress")),
        )
        if not resv_draft.get("customer_name") and llm_fields.get("customer_name"):
            cname = str(llm_fields["customer_name"]).strip()
            if (
                2 <= len(cname) <= 80
                and not any(ch.isdigit() for ch in cname)
                and not any(w in _RESERVATION_NON_NAME_WORDS for w in cname.lower().split())
            ):
                resv_draft["customer_name"] = cname.title()
        if not resv_draft.get("customer_phone") and llm_fields.get("customer_phone"):
            digits = re.sub(r"\D", "", str(llm_fields["customer_phone"]))
            if 8 <= len(digits) <= 15:
                resv_draft["customer_phone"] = str(llm_fields["customer_phone"]).strip()
        if not resv_draft.get("payment_method") and llm_fields.get("payment_method"):
            resv_draft["payment_method"] = extract_payment_method(str(llm_fields["payment_method"])) or str(
                llm_fields["payment_method"]
            ).strip()
        if llm_fields.get("quantity") is not None:
            try:
                q_val = int(str(llm_fields["quantity"]).strip())
                if 1 <= q_val <= 20:
                    resv_draft["quantity"] = q_val
            except ValueError:
                pass

    missing_fields: list[str] = []
    if not resv_draft.get("customer_name"):
        missing_fields.append("Nome completo")
    if not resv_draft.get("customer_phone"):
        missing_fields.append("Telefone / WhatsApp com DDD")
    if not resv_draft.get("payment_method"):
        missing_fields.append("Forma de pagamento prevista (PIX, Cartão ou Dinheiro)")

    if missing_fields:
        collected_parts: list[str] = [
            f"Produto: {resv_draft['quantity']}x {matched_product['name']} ({matched_product['sku']}) — R$ {matched_product['price']}"
        ]
        if resv_draft.get("customer_name"):
            collected_parts.append(f"Nome: {resv_draft['customer_name']}")
        if resv_draft.get("customer_phone"):
            collected_parts.append(f"Telefone: {resv_draft['customer_phone']}")
        if resv_draft.get("payment_method"):
            collected_parts.append(f"Pagamento: {resv_draft['payment_method']}")
        missing_lines = "\n".join(f"- {item}" for item in missing_fields)
        fallback_ask = (
            "Você pode reservar este produto para retirar e pagar na loja normalmente (reserva válida por 24 horas).\n\n"
            + "\n".join(collected_parts)
            + "\n\nPara confirmar a reserva e avisar o responsável de vendas no WhatsApp, informe:\n"
            + missing_lines
            + "\n\nSe preferir comprar direto pelo site, é só pedir para adicionar ao carrinho."
        )
        reply = humanize_agent_reply(
            agent_name="sales",
            role_instruction=(
                "Você é o atendente comercial da AKITEM fechando uma reserva para retirada e pagamento na loja.\n"
                f"Dados já confirmados: {collected_parts}.\n"
                f"Dados que AINDA FALTAM: {missing_fields}.\n"
                "Converse de forma calorosa e direta, confirme o produto encontrado e peça apenas os dados que ainda faltam "
                "(não repita campos que o cliente já forneceu; nunca peça o telefone se ele já estiver preenchido)."
            ),
            state=state,
            runtime=runtime,
            fallback_reply=fallback_ask,
        )
        extracted = dict(state.get("extracted_entities") or {})
        extracted["reservation_in_progress"] = True
        extracted["reservation_draft"] = resv_draft
        extracted["last_product_id"] = matched_product["id"]
        extracted["last_product_sku"] = matched_product["sku"]
        extracted["last_product_name"] = matched_product["name"]
        extracted["last_product_price"] = str(matched_product["price"])
        return {
            "assigned_agent": "sales",
            "agent_trace": next_trace(state, "sales"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "rag_context": existing_rag,
            "extracted_entities": extracted,
            "cart_token": runtime.tool_ctx.cart_token,
            "final_response": reply,
            "execution_status": "completed",
        }

    qty = min(int(resv_draft.get("quantity") or 1), sellable)
    customer_name = str(resv_draft["customer_name"])
    customer_phone = str(resv_draft["customer_phone"])
    payment_method = str(resv_draft["payment_method"])
    resv = execute_authorized_tool(
        agent_name="sales",
        tool_name="create_reservation",
        tool_args={
            "product_id": matched_product["id"],
            "quantity": qty,
            "customer_name": customer_name,
            "customer_phone": customer_phone,
            "payment_method": payment_method,
            "notes": f"Cliente: {customer_name} | Telefone: {customer_phone} | Pagamento: {payment_method} | Retirada na loja",
        },
        ctx=runtime.tool_ctx,
    )
    new_tools.append(resv)
    extracted = dict(state.get("extracted_entities") or {})
    extracted["reservation_in_progress"] = False
    extracted["reservation_draft"] = {}
    if resv.get("ok"):
        rdata = resv["data"]
        sent_cnt = int((rdata.get("staff_notification") or {}).get("wuzapi_sent_count") or 0)
        staff_line = (
            "Sua reserva já foi encaminhada no WhatsApp para o responsável de vendas separar o produto "
            if sent_cnt > 0
            else "Sua reserva já foi registrada para o responsável de vendas separar o produto "
        )
        fallback_done = (
            f"Reserva confirmada para {customer_name}! Código {rdata['reservation_code']} para "
            f"{rdata['quantity']}x {rdata['product_name']} (válida por 24 horas até {rdata.get('expires_at_brasilia') or 'amanhã'} no horário de Brasília).\n\n"
            f"Cliente: {customer_name}\n"
            f"Telefone: {customer_phone}\n"
            f"Forma de pagamento: {payment_method}\n"
            f"{staff_line}"
            "e você só chegar na loja, pagar e retirar. Se preferir, também posso adicionar no carrinho.\n"
            f"Estoque restante disponível: {rdata['remaining_sellable_stock']} un."
        )
        extracted["last_action"] = "converted"
        extracted["last_completed_workflow"] = "reservation"
        extracted["last_product_id"] = matched_product["id"]
        extracted["last_product_sku"] = matched_product["sku"]
        extracted["last_product_name"] = matched_product["name"]
        extracted["last_product_price"] = str(matched_product["price"])
        reply = humanize_agent_reply(
            agent_name="sales",
            role_instruction=(
                "Você é o atendente da AKITEM confirmando que a reserva foi concluída.\n"
                f"Status do envio WhatsApp à equipe de vendas: wuzapi_sent_count={sent_cnt} "
                "(só mencione envio ao WhatsApp do vendedor se wuzapi_sent_count > 0).\n"
                "Informe com simpatia o código da reserva, o produto reservado, validade de 24 horas "
                "e explique que é só chegar à loja para pagar e retirar."
            ),
            state=state,
            runtime=runtime,
            fallback_reply=fallback_done,
            required_tokens=[rdata["reservation_code"]],
        )
    else:
        reply = f"Não foi possível concluir a reserva: {resv.get('error')}."
    return {
        "assigned_agent": "sales",
        "agent_trace": next_trace(state, "sales"),
        "iteration_count": iteration,
        "tool_results": existing_tools + new_tools,
        "rag_context": existing_rag,
        "extracted_entities": extracted,
        "cart_token": runtime.tool_ctx.cart_token,
        "final_response": reply,
        "execution_status": "completed",
    }


def make_sales_node(runtime: AgentRuntime):
    """Create the Sales Agent LangGraph node."""

    def sales_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        existing_rag = list(state.get("rag_context") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}
        lower_msg = state.get("current_message", "").lower()

        # Fluxo de reserva (coleta direta + notificacao WhatsApp ao responsavel de vendas sem depender de ferramentas externas extras)
        if state.get("intent") != "commercial_downsell" and (
            bool(recent_entities.get("reservation_in_progress"))
            or any(kw in lower_msg for kw in ("reservar", "reserva", "segurar"))
        ):
            return _handle_reservation_turn(
                state=state,
                runtime=runtime,
                iteration=iteration,
                existing_tools=existing_tools,
                existing_rag=existing_rag,
                recent_entities=recent_entities,
            )

        # Down-sell comercial acionado por recusa, objecao de preco ou tentativa de encerrar a conversa
        if state.get("intent") == "commercial_downsell":
            msg_text = state.get("current_message", "")
            ref_id = recent_entities.get("last_product_id")
            ref_sku = extract_sku(msg_text) or recent_entities.get("last_product_sku")
            ref_name = recent_entities.get("last_product_name")
            ref_price = recent_entities.get("last_product_price")
            downsell_tools: list[dict[str, Any]] = []

            if ref_sku and (ref_id is None or ref_sku != recent_entities.get("last_product_sku")):
                det = execute_authorized_tool(
                    agent_name="sales",
                    tool_name="get_product_details",
                    tool_args={"identifier": ref_sku},
                    ctx=runtime.tool_ctx,
                )
                downsell_tools.append(det)
                if det.get("ok"):
                    ref_id = det["data"]["id"]
                    ref_sku = det["data"]["sku"]
                    ref_name = det["data"]["name"]
                    ref_price = det["data"]["price"]
            elif ref_id is None:
                term = extract_product_search_term(msg_text)
                if term:
                    srch = execute_authorized_tool(
                        agent_name="sales",
                        tool_name="search_products",
                        tool_args={"query": term, "limit": 1},
                        ctx=runtime.tool_ctx,
                    )
                    downsell_tools.append(srch)
                    found = srch.get("data", {}).get("items", []) if srch.get("ok") else []
                    if found:
                        ref_id = found[0]["id"]
                        ref_sku = found[0]["sku"]
                        ref_name = found[0]["name"]
                        ref_price = found[0]["price"]

            rec_args: dict[str, Any] = {"strategy": "downsell", "max_results": 2}
            if ref_id is not None:
                rec_args["product_id"] = int(ref_id)

            downsell_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="recommend_products",
                tool_args=rec_args,
                ctx=runtime.tool_ctx,
            )
            downsell_tools.append(downsell_res)
            rec_data = downsell_res.get("data", {}) if downsell_res.get("ok") else {}
            alts = list(rec_data.get("recommendations") or [])[:2]

            # Se o item de referencia tem preco conhecido, filtra apenas alternativas mais baratas
            if ref_price is not None:
                try:
                    ref_val = float(str(ref_price).replace(",", "."))
                    cheaper_only = [
                        a for a in alts if float(str(a.get("price", 0)).replace(",", ".")) < ref_val
                    ]
                    if cheaper_only:
                        alts = cheaper_only[:2]
                except ValueError:
                    pass

            fallback_reply = format_downsell_proposal(
                reference_name=ref_name,
                reference_price=str(ref_price) if ref_price is not None else None,
                alternatives=alts,
                trigger="objection",
            )
            reply = humanize_agent_reply(
                agent_name="sales",
                role_instruction=(
                    "Você é o atendente comercial da AKITEM. O cliente hesitou, achou caro ou tentou encerrar sem levar o produto.\n"
                    "Com simpatia e sem insistência chata, apresente apenas as alternativas mais baratas listadas nos fatos do sistema, "
                    "mantendo exatamente os nomes, especificações resumidas e preços em R$, e convide para reservar ou colocar no carrinho se gostar."
                ),
                state=state,
                runtime=runtime,
                fallback_reply=fallback_reply,
            )
            extracted = dict(state.get("extracted_entities") or {})
            if ref_sku:
                extracted["downsell_offered_for_sku"] = ref_sku
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + downsell_tools,
                "rag_context": existing_rag,
                "extracted_entities": extracted,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        llm_result = run_llm_tool_loop(
            agent_name="sales",
            system_prompt=SALES_SYSTEM_PROMPT,
            state=state,
            runtime=runtime,
        )
        if llm_result is not None:
            reply, new_tools, new_rag = llm_result
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "rag_context": existing_rag + new_rag,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # Deterministic backend-tool execution path (offline / no API key)
        message = state.get("current_message", "")
        lower = message.lower()
        new_tools: list[dict[str, Any]] = []

        # 1. Inspect cart if explicitly requested without adding
        if "carrinho" in lower and not any(k in lower for k in ("adicionar", "colocar", "por ", "incluir")):
            cart_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="get_cart",
                tool_args={"include_items": True},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(cart_res)
            cart_data = cart_res.get("data", {})
            items = cart_data.get("items", [])
            if not items:
                reply = (
                    "Seu carrinho está vazio no momento. Posso buscar produtos no catálogo "
                    "ou recomendar nossas ofertas em destaque para você!"
                )
            else:
                lines = [
                    f"- {it['quantity']}x {it['name']} (R$ {it['line_total']})"
                    for it in items
                ]
                reply = (
                    "Resumo do seu carrinho AKITEM:\n"
                    + "\n".join(lines)
                    + f"\nSubtotal: R$ {cart_data['subtotal']} | Frete: R$ {cart_data['shipping_fee']} "
                    f"| Total: R$ {cart_data['total_amount']}."
                )
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 2. Look up product by SKU, active reservation draft, memory, or search term
        sku = extract_sku(message)
        matched_product: dict[str, Any] | None = None
        is_reservation_flow = bool(recent_entities.get("reservation_in_progress")) or any(
            kw in lower for kw in ("reservar", "reserva", "segurar")
        )
        resv_draft: dict[str, Any] = dict(recent_entities.get("reservation_draft") or {})

        if sku:
            detail_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="get_product_details",
                tool_args={"identifier": sku},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(detail_res)
            if detail_res.get("ok"):
                matched_product = detail_res["data"]
        elif recent_entities.get("reservation_in_progress") and (
            resv_draft.get("product_id") or recent_entities.get("last_product_id")
        ):
            ref_pid = int(resv_draft.get("product_id") or recent_entities["last_product_id"])
            detail_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="get_product_details",
                tool_args={"identifier": str(ref_pid)},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(detail_res)
            if detail_res.get("ok"):
                matched_product = detail_res["data"]
        else:
            term = extract_product_search_term(message)
            if term:
                search_res = execute_authorized_tool(
                    agent_name="sales",
                    tool_name="search_products",
                    tool_args={"query": term, "limit": 5},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(search_res)
                items = search_res.get("data", {}).get("items", []) if search_res.get("ok") else []
                if items:
                    matched_product = items[0]
            if matched_product is None and is_reservation_flow and recent_entities.get("last_product_id"):
                detail_res = execute_authorized_tool(
                    agent_name="sales",
                    tool_name="get_product_details",
                    tool_args={"identifier": str(recent_entities["last_product_id"])},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(detail_res)
                if detail_res.get("ok"):
                    matched_product = detail_res["data"]
            if matched_product is None and term and not is_reservation_flow:
                # Check vectorized PDF catalogs (FAISS) before falling back to featured items
                kb_res = execute_authorized_tool(
                    agent_name="sales",
                    tool_name="search_knowledge_base",
                    tool_args={"query": message, "k": 5},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(kb_res)
                kb_hits = kb_res.get("data", {}).get("results", []) if kb_res.get("ok") else []
                if kb_hits:
                    doc_lines = [
                        f"- [{h.get('original_filename') or h.get('filename')}, p. {h.get('page')}]: "
                        f"{str(h.get('excerpt', ''))[:260]}"
                        for h in kb_hits[:3]
                    ]
                    reply = (
                        f"Encontrei referências para {term} nos catálogos da loja AKITEM:\n"
                        + "\n".join(doc_lines)
                        + "\nDeseja que eu verifique mais detalhes ou encaminhe para nossa equipe confirmar a retirada?"
                    )
                    return {
                        "assigned_agent": "sales",
                        "agent_trace": next_trace(state, "sales"),
                        "iteration_count": iteration,
                        "tool_results": existing_tools + new_tools,
                        "rag_context": existing_rag + kb_hits,
                        "cart_token": runtime.tool_ctx.cart_token,
                        "final_response": reply,
                        "execution_status": "completed",
                    }

                # Fallback to featured catalog listing
                feat_res = execute_authorized_tool(
                    agent_name="sales",
                    tool_name="search_products",
                    tool_args={"in_stock_only": True, "limit": 4},
                    ctx=runtime.tool_ctx,
                )
                new_tools.append(feat_res)
                feat_items = feat_res.get("data", {}).get("items", []) if feat_res.get("ok") else []
                catalog_lines = [
                    f"- {p['name']} ({p['sku']}): R$ {p['price']} — {p['inventory']['sellable_quantity']} un. disponíveis"
                    for p in feat_items
                ]
                reply = (
                    f"Não encontrei um item exato para '{term}', mas confira nossos destaques disponíveis na AKITEM:\n"
                    + "\n".join(catalog_lines)
                )
                return {
                    "assigned_agent": "sales",
                    "agent_trace": next_trace(state, "sales"),
                    "iteration_count": iteration,
                    "tool_results": existing_tools + new_tools,
                    "cart_token": runtime.tool_ctx.cart_token,
                    "final_response": reply,
                    "execution_status": "completed",
                }

        if matched_product is None:
            reply = "Posso ajudar a encontrar produtos, preços, promoções ou montar seu carrinho. Qual item você procura?"
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 3. Check authoritative operational inventory
        inv_res = execute_authorized_tool(
            agent_name="sales",
            tool_name="check_inventory",
            tool_args={"product_id": matched_product["id"]},
            ctx=runtime.tool_ctx,
        )
        new_tools.append(inv_res)
        inv = inv_res.get("data", {})
        sellable = int(inv.get("sellable_quantity", 0))

        # 4. Out of stock -> strict Down-Sell (max 2 alternatives)
        if sellable <= 0:
            downsell_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="recommend_products",
                tool_args={
                    "product_id": matched_product["id"],
                    "strategy": "downsell",
                    "max_results": 2,
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(downsell_res)
            alts = downsell_res.get("data", {}).get("recommendations", [])[:2]
            alt_lines = [
                f"{idx}. {a['name']} ({a['sku']}) — R$ {a['price']} ({a['inventory']['sellable_quantity']} un. em estoque)"
                for idx, a in enumerate(alts, start=1)
            ]
            reply = (
                f"No momento o produto {matched_product['name']} ({matched_product['sku']}) "
                "está indisponível no estoque operacional.\n"
                "Preparei até 2 alternativas disponíveis com valor mais acessível para você:\n"
                + ("\n".join(alt_lines) if alt_lines else "Nenhuma alternativa disponível no momento.")
                + "\nDeseja adicionar alguma dessas opções ao carrinho ou reservar para retirada na loja?"
            )
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 5. Reservation flow (coleta nome, telefone, forma de pagamento e notifica responsavel de vendas via Wuzapi)
        if is_reservation_flow:
            resv_draft["product_id"] = matched_product["id"]
            resv_draft["product_name"] = matched_product["name"]
            resv_draft["product_sku"] = matched_product["sku"]
            resv_draft["quantity"] = extract_quantity(
                message, default=int(resv_draft.get("quantity") or 1)
            )
            found_name = _extract_reservation_customer_name(
                message,
                runtime,
                allow_comma_fallback=bool(recent_entities.get("reservation_in_progress")),
            )
            found_phone = extract_phone(message) or recent_entities.get("whatsapp_sender_phone")
            found_payment = extract_payment_method(message)

            if found_name:
                resv_draft["customer_name"] = found_name
            if found_phone:
                resv_draft["customer_phone"] = str(found_phone)
            if found_payment:
                resv_draft["payment_method"] = found_payment

            missing_fields: list[str] = []
            if not resv_draft.get("customer_name"):
                missing_fields.append("Nome completo")
            if not resv_draft.get("customer_phone"):
                missing_fields.append("Telefone / WhatsApp com DDD")
            if not resv_draft.get("payment_method"):
                missing_fields.append("Forma de pagamento prevista (PIX, Cartão ou Dinheiro)")

            if missing_fields:
                collected_parts: list[str] = [
                    f"Produto: {resv_draft['quantity']}x {matched_product['name']} ({matched_product['sku']}) — R$ {matched_product['price']}"
                ]
                if resv_draft.get("customer_name"):
                    collected_parts.append(f"Nome: {resv_draft['customer_name']}")
                if resv_draft.get("customer_phone"):
                    collected_parts.append(f"Telefone: {resv_draft['customer_phone']}")
                if resv_draft.get("payment_method"):
                    collected_parts.append(f"Pagamento: {resv_draft['payment_method']}")

                missing_lines = "\n".join(f"- {item}" for item in missing_fields)
                reply = (
                    "Você pode reservar este produto para retirar e pagar na loja normalmente (reserva válida por 24 horas).\n\n"
                    + "\n".join(collected_parts)
                    + "\n\nPara confirmar a reserva e avisar o responsável de vendas no WhatsApp, informe:\n"
                    + missing_lines
                    + "\n\nSe preferir comprar direto pelo site, é só pedir para adicionar ao carrinho."
                )
                extracted = dict(state.get("extracted_entities") or {})
                extracted["reservation_in_progress"] = True
                extracted["reservation_draft"] = resv_draft
                extracted["last_product_id"] = matched_product["id"]
                extracted["last_product_sku"] = matched_product["sku"]
                extracted["last_product_name"] = matched_product["name"]
                extracted["last_product_price"] = str(matched_product["price"])
                return {
                    "assigned_agent": "sales",
                    "agent_trace": next_trace(state, "sales"),
                    "iteration_count": iteration,
                    "tool_results": existing_tools + new_tools,
                    "extracted_entities": extracted,
                    "cart_token": runtime.tool_ctx.cart_token,
                    "final_response": reply,
                    "execution_status": "completed",
                }

            qty = int(resv_draft.get("quantity") or 1)
            customer_name = str(resv_draft["customer_name"])
            customer_phone = str(resv_draft["customer_phone"])
            payment_method = str(resv_draft["payment_method"])
            resv = execute_authorized_tool(
                agent_name="sales",
                tool_name="create_reservation",
                tool_args={
                    "product_id": matched_product["id"],
                    "quantity": qty,
                    "customer_name": customer_name,
                    "customer_phone": customer_phone,
                    "payment_method": payment_method,
                    "notes": f"Cliente: {customer_name} | Telefone: {customer_phone} | Pagamento: {payment_method} | Retirada na loja",
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(resv)
            extracted = dict(state.get("extracted_entities") or {})
            extracted["reservation_in_progress"] = False
            extracted["reservation_draft"] = {}
            if resv.get("ok"):
                rdata = resv["data"]
                sent_cnt = int((rdata.get("staff_notification") or {}).get("wuzapi_sent_count") or 0)
                staff_line = (
                    "Sua reserva já foi encaminhada no WhatsApp para o responsável de vendas separar o produto "
                    if sent_cnt > 0
                    else "Sua reserva já foi registrada para o responsável de vendas separar o produto "
                )
                reply = (
                    f"Reserva confirmada para {customer_name}! Código {rdata['reservation_code']} para "
                    f"{rdata['quantity']}x {rdata['product_name']} (válida por 24 horas).\n\n"
                    f"Cliente: {customer_name}\n"
                    f"Telefone: {customer_phone}\n"
                    f"Forma de pagamento: {payment_method}\n"
                    f"{staff_line}"
                    "e você só chegar na loja, pagar e retirar. Se preferir, também posso adicionar no carrinho.\n"
                    f"Estoque restante disponível: {rdata['remaining_sellable_stock']} un."
                )
            else:
                reply = f"Não foi possível concluir a reserva: {resv.get('error')}."
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "extracted_entities": extracted,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 6. Add to cart flow
        if any(kw in lower for kw in ("adicionar", "colocar no carrinho", "comprar", "incluir no carrinho")):
            qty = extract_quantity(message, default=1)
            cart_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="add_to_cart",
                tool_args={"product_id": matched_product["id"], "quantity": qty},
                ctx=runtime.tool_ctx,
            )
            new_tools.append(cart_res)
            comp_res = execute_authorized_tool(
                agent_name="sales",
                tool_name="recommend_products",
                tool_args={
                    "product_id": matched_product["id"],
                    "strategy": "complementary",
                    "max_results": 2,
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(comp_res)
            if cart_res.get("ok"):
                cdata = cart_res["data"]
                comps = comp_res.get("data", {}).get("recommendations", [])
                comp_text = (
                    "\nCombina muito bem com: "
                    + ", ".join(f"{c['name']} (R$ {c['price']})" for c in comps)
                    if comps
                    else ""
                )
                reply = (
                    f"Adicionei {qty}x {matched_product['name']} ao seu carrinho.\n"
                    f"Subtotal atual: R$ {cdata['subtotal']} | Total com frete: R$ {cdata['total_amount']}."
                    f"{comp_text}"
                )
            else:
                reply = f"Não foi possível adicionar ao carrinho: {cart_res.get('error')}."
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
                "cart_token": runtime.tool_ctx.cart_token,
                "final_response": reply,
                "execution_status": "completed",
            }

        # 7. Default commercial quote + contextual upsell
        upsell_res = execute_authorized_tool(
            agent_name="sales",
            tool_name="recommend_products",
            tool_args={
                "product_id": matched_product["id"],
                "strategy": "upsell",
                "max_results": 2,
            },
            ctx=runtime.tool_ctx,
        )
        new_tools.append(upsell_res)
        upsells = upsell_res.get("data", {}).get("recommendations", [])
        upsell_text = (
            "\nSugestões de upgrade / complemento: "
            + "; ".join(f"{u['name']} ({u['sku']}) por R$ {u['price']}" for u in upsells)
            if upsells
            else ""
        )
        reply = (
            f"{matched_product['name']} ({matched_product['sku']}) custa R$ {matched_product['price']} "
            f"e tem {sellable} unidade(s) disponíveis no estoque operacional.\n"
            f"{matched_product['description']}{upsell_text}\n"
            "Posso adicionar ao seu carrinho ou criar uma reserva de 24h para retirada na loja?"
        )
        return {
            "assigned_agent": "sales",
            "agent_trace": next_trace(state, "sales"),
            "iteration_count": iteration,
            "tool_results": existing_tools + new_tools,
            "cart_token": runtime.tool_ctx.cart_token,
            "final_response": reply,
            "execution_status": "completed",
        }

    return sales_node
