"""Agente comercial: busca de produtos, precos, upsell/down-sell, carrinho e reservas."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    bump_iteration,
    extract_product_search_term,
    extract_quantity,
    extract_sku,
    next_trace,
    run_llm_tool_loop,
)
from app.agents.state import AgentRuntime, AgentState
from app.services.staff_notifications import (
    build_stock_reservation_message,
    dispatch_staff_notification,
)
from app.tools.registry import execute_authorized_tool

_RESERVATION_NAME_RE = re.compile(
    r"(?:meu nome [ée]|me chamo|em nome de|para\s+(?:o|a)?|nome\s*[:\-])\s*"
    r"([A-ZÀ-Ÿa-zà-ÿ]+(?:\s+[A-ZÀ-Ÿa-zà-ÿ]+){0,2})",
    re.IGNORECASE,
)


def _extract_reservation_customer_name(message: str, runtime: AgentRuntime) -> str | None:
    if runtime.tool_ctx.user is not None and runtime.tool_ctx.user.full_name:
        return runtime.tool_ctx.user.full_name
    m = _RESERVATION_NAME_RE.search(message)
    if m:
        candidate = m.group(1).strip(" ,.-")
        lower = candidate.lower()
        if lower not in {"retirada", "retirar", "loja", "mim", "hoje", "amanha", "amanhã"}:
            return candidate.title()
    return None

SALES_SYSTEM_PROMPT = (
    "Você é um atendente comercial simpático da loja AKITEM.\n"
    "Como atender:\n"
    "1. Para consultas de produtos, chame primeiro search_products / get_product_details / check_inventory.\n"
    "2. Se search_products não encontrar o item na vitrine online, chame OBRIGATORIAMENTE "
    "search_knowledge_base(query=<produto>, k=6) para verificar o catálogo completo da loja antes de responder.\n"
    "3. Apresente cada produto de forma limpa, sem emojis e sem caracteres especiais:\n"
    "   Nome do Produto\n"
    "   Especificações: principais detalhes de forma breve\n"
    "   Preço: R$ XX,XX\n"
    "   Estoque: Disponível (X unidades) ou Esgotado\n"
    "4. QUANDO O CLIENTE PEDIR PARA ADICIONAR NO CARRINHO:\n"
    "   - Se o produto existir na vitrine online (product_id encontrado via search_products), "
    "chame add_to_cart(product_id=..., quantity=...) imediatamente!\n"
    "   - Confirme o item adicionado, informe o subtotal/total e oriente em 2 linhas como finalizar a compra: "
    "clique em Carrinho no topo da página, confira os itens, clique em Finalizar Compra, faça login ou cadastro "
    "rápido e escolha a forma de pagamento.\n"
    "   - Se o item existir apenas no catálogo da loja física (não cadastrado na vitrine online), informe com "
    "gentileza que ele pode ser reservado para retirada na loja física normalmente.\n"
    "5. QUANDO O CLIENTE DISSER QUE QUER RESERVAR:\n"
    "   - Se o produto tiver product_id na vitrine online, chame create_reservation(product_id=..., quantity=...).\n"
    "   - Diga claramente que ele pode reservar para retirar na loja normalmente (com validade de 24 horas) "
    "ou, se preferir comprar pelo site, pode pedir para adicionar no carrinho e oriente brevemente como finalizar "
    "a compra (clicar em Carrinho no topo da página e depois em Finalizar Compra).\n"
    "6. DOWN-SELL COMERCIAL: Se o produto estiver esgotado, OU se o cliente recusar, achar caro, "
    "hesitar ou tentar encerrar a conversa sem comprar/reservar, chame recommend_products("
    "product_id=<id_do_produto>, strategy='downsell', max_results=2) e ofereça até 2 opções parecidas "
    "em estoque com PREÇO MENOR.\n"
    "7. COMPORTAMENTO NATURAL: Nunca force venda se o cliente apenas mandou 'bom dia', 'feliz natal', "
    "figurinhas ou uma saudação casual. Responda educadamente como um atendente humano.\n"
    "8. Texto curto, organizado, humanizado, SEM emojis e SEM símbolos de markdown."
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


def make_sales_node(runtime: AgentRuntime):
    """Create the Sales Agent LangGraph node."""

    def sales_node(state: AgentState) -> dict[str, Any]:
        iteration = bump_iteration(state)
        existing_tools = list(state.get("tool_results") or [])
        existing_rag = list(state.get("rag_context") or [])
        working_memory = state.get("working_memory") or {}
        recent_entities = working_memory.get("recent_entities") or {}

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

            reply = format_downsell_proposal(
                reference_name=ref_name,
                reference_price=str(ref_price) if ref_price is not None else None,
                alternatives=alts,
                trigger="objection",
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

        # 2. Look up product by SKU or search term
        sku = extract_sku(message)
        matched_product: dict[str, Any] | None = None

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
        else:
            term = extract_product_search_term(message)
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
            elif term:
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

        # 5. Reservation flow (encaminha nome + produto direto para os responsaveis do estoque)
        if any(kw in lower for kw in ("reservar", "reserva", "segurar")):
            qty = extract_quantity(message, default=1)
            customer_name = _extract_reservation_customer_name(message, runtime)
            note_label = (
                f"Cliente: {customer_name} | Retirada e pagamento na loja"
                if customer_name
                else "Reserva solicitada via WhatsApp | Retirada e pagamento na loja"
            )
            resv = execute_authorized_tool(
                agent_name="sales",
                tool_name="create_reservation",
                tool_args={
                    "product_id": matched_product["id"],
                    "quantity": qty,
                    "notes": note_label,
                },
                ctx=runtime.tool_ctx,
            )
            new_tools.append(resv)
            if resv.get("ok"):
                rdata = resv["data"]
                stock_msg = build_stock_reservation_message(
                    customer_name=customer_name,
                    product_name=rdata["product_name"],
                    product_sku=rdata["product_sku"],
                    quantity=rdata["quantity"],
                    reservation_code=rdata["reservation_code"],
                )
                dispatch_staff_notification(
                    department="estoque",
                    event_type="reservation",
                    message=stock_msg,
                    reference_code=rdata["reservation_code"],
                )
                who_txt = f" em nome de {customer_name}" if customer_name else ""
                reply = (
                    f"Reserva confirmada{who_txt}! Código {rdata['reservation_code']} para "
                    f"{rdata['quantity']}x {rdata['product_name']} (válida por 24 horas).\n"
                    "Sua reserva já foi encaminhada para os responsáveis pelo estoque separarem o produto "
                    "para você só chegar na loja, pagar e retirar. Se preferir, também posso adicionar no carrinho.\n"
                    f"Estoque restante disponível: {rdata['remaining_sellable_stock']} un."
                )
            else:
                reply = f"Não foi possível concluir a reserva: {resv.get('error')}."
            return {
                "assigned_agent": "sales",
                "agent_trace": next_trace(state, "sales"),
                "iteration_count": iteration,
                "tool_results": existing_tools + new_tools,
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
