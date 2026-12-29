"""Reserva pela conversa: retirar na loja ou receber em casa, coleta dos dados, consulta e troca de opcao."""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Any, Final

from sqlalchemy.exc import SQLAlchemyError

from app.agents.base import (
    extract_json_fields_with_llm,
    extract_payment_method,
    extract_phone,
    extract_sku,
    plausible_phone,
)
from app.agents.buying import said_position, said_quantity
from app.agents.customer_name import told_name, without_name
from app.agents.fact_check import has_question
from app.agents.product_cards import cards, price_text
from app.agents.product_lookup import (
    Product,
    as_last_product,
    find_products,
    fresh,
    named_in,
    out_of_stock_text,
    product_details,
    shown_entry,
)
from app.agents.state import AgentRuntime
from app.agents.turn import AgentTurn
from app.services import store_config_service
from app.services.order_messages import money
from app.services.staff_notifications import RESERVATION_LINE
from app.text_match import product_words
from app.tools.store_tools import PICKUP_NEEDS_ACCOUNT

MAX_PER_RESERVATION: Final = 20
# Viu outro produto no meio da reserva e trocou: "quero esse"
_THIS_ONE_RE: Final = re.compile(r"\b(?:quero|vou querer|prefiro|troca por|muda para) (?:ess[ae]|est[ae])\b", re.IGNORECASE)
RESERVATION_CODE_RE = re.compile(r"\bRES-\d{8}-[A-Z0-9]{4,8}\b", re.IGNORECASE)

_RESERVATION_NON_NAME_WORDS = {
    "retirada", "retirar", "loja", "mim", "hoje", "amanha", "amanhã", "quero", "reservar",
    "reserva", "segurar", "pix", "cartao", "cartão", "credito", "crédito", "debito",
    "débito", "dinheiro", "boleto", "pagamento", "telefone", "whatsapp", "celular",
    "unidade", "unidades",
}

# O que falta perguntar, na ordem em que o cliente le
_REQUIRED = {
    "customer_name": "Nome completo",
    "customer_phone": "Telefone / WhatsApp com DDD",
    # So na retirada: pelo site, o cliente escolhe na hora de pagar
    "payment_method": "Forma de pagamento na loja (PIX, Cartão ou Dinheiro)",
}

_CHOICE_QUESTION = "Você quer retirar na loja ou receber em casa?"
_PICKUP_RE = re.compile(
    r"\bretir\w+|\bbusc(?:o|ar|a-lo)\b|\bpeg(?:o|ar)\b|\bna loja\b|\bno balc[aã]o\b"
    r"|\bpass(?:o|ar) (?:a[ií]|l[aá]|na|amanh[aã]|hoje)\b|\bvou (?:a[ií]|at[eé])\b",
    re.IGNORECASE,
)
_DELIVERY_RE = re.compile(
    r"\bentreg(?:a|ar|ue|uem)\b|\bem casa\b|\bminha (?:casa|resid[eê]ncia)\b|\bmeu endere[cç]o\b", re.IGNORECASE
)
# "nao vou retirar", "em vez de entregar": a opcao que o cliente esta deixando
_LEFT_RE = re.compile(
    r"\b(?:em vez de |ao inv[eé]s de |no lugar de |n[aã]o (?:vou |quero |posso |consigo |d[aá] )?(?:mais )?(?:conseguir |poder )?)"
    r"(?:para |pra )?(?:a )?(?:retir\w+|busc\w+|peg\w+|entreg\w+|receb\w+)(?: (?:na loja|em casa))?",
    re.IGNORECASE,
)
_CHANGED_MIND_RE = re.compile(
    r"\b(?:na verdade|mud(?:ar|a|ei|o)|prefir[oa]|em vez|ao inv[eé]s|no lugar|agora quero|n[aã]o (?:vou|quero|consigo|d[aá])"
    r"|n[aã]o posso|decidi|resolvi|melhor (?:retirar|buscar|pegar|entregar|receber)"
    # So a troca da reserva: "trocar o produto na loja" e outro assunto
    r"|tro(?:car|ca|co|quei) (?:(?:a|minha|para|pra) )*(?:reserva|retirada|entrega|retirar|receber|entregar))\b",
    re.IGNORECASE,
)


def chosen_fulfillment(message: str, *, answering: bool = False) -> str | None:
    """"pickup", "delivery" ou nada, quando o cliente nao disse ou citou as duas. `answering`: a IA perguntou."""
    text = _LEFT_RE.sub(" ", message)
    pickup, delivery = bool(_PICKUP_RE.search(text)), bool(_DELIVERY_RE.search(text))
    if not (pickup or delivery) and answering:
        pickup, delivery = (re.search(rf"\b{word}\b", text, re.IGNORECASE) is not None for word in ("loja", "casa"))
    if pickup == delivery:
        return None
    return "pickup" if pickup else "delivery"


def wants_other_fulfillment(message: str) -> bool:
    """"Na verdade, entrega aqui em casa": o cliente que ja reservou mudou de ideia."""
    if _CHANGED_MIND_RE.search(message) is None or (chosen := chosen_fulfillment(message)) is None:
        return False
    # "Na loja" sozinho pode ser qualquer pergunta sobre a loja
    return chosen == "delivery" or re.search(r"\b(?:retir|busc|peg|pass)", message, re.IGNORECASE) is not None


def _customer_name(turn: AgentTurn, *, answering: bool = False) -> str | None:
    user = turn.runtime.tool_ctx.user
    if user is not None and user.full_name:
        return user.full_name
    if name := told_name(turn.message):
        return name
    if answering:
        for part in re.split(r"[,;\n]+", turn.message):
            words = part.strip(" .:-").split()
            if 2 <= len(words) <= 4 and (name := told_name(part, waiting="")) and len(name.split()) == len(words):
                return name
    return turn.memory.get("customer_name")


def reservation_minutes(runtime: AgentRuntime) -> int:
    try:
        snap = store_config_service.get_store_settings_snapshot(runtime.tool_ctx.db)
        return max(1, min(1440, int(snap.get("reservation_ttl_minutes") or 30)))
    except (SQLAlchemyError, TypeError, ValueError):
        return 30


def _with_link(text: str, data: dict[str, Any]) -> str:
    """O link sai em uma linha so dele: vira botao no WhatsApp e no chat do site."""
    link = data.get("payment_url")
    if data.get("fulfillment") == "pickup" or (link and link in text):
        return text
    return f"{text}\n\n{RESERVATION_LINE}{link}" if link else (
        f"{text}\n\nPara pagar, abra Reservas no site da loja e digite o código."
    )


# Consulta de uma reserva que ja existe


def answer_reservation_lookup(turn: AgentTurn) -> dict[str, Any]:
    """Responde por codigo RES- ou telefone: prazo restante, vencimento ou pedido gerado."""
    said = RESERVATION_CODE_RE.search(turn.message)
    code = said.group(0).upper() if said else turn.memory.get("last_reservation_code")
    phone = (
        extract_phone(turn.message)
        or turn.memory.get("last_reservation_phone")
        or turn.memory.get("whatsapp_sender_phone")
    )
    if not code and not phone:
        return turn.reply(
            turn.write(
                "Peça em 1 frase curta o código RES- para consultar a reserva do cliente.",
                "Posso consultar sua reserva agora! Me informe o código da reserva (ex.: RES-...) "
                "que aparece na confirmação.",
            )
        )

    found = turn.use(
        "check_reservation",
        reservation_code=str(code) if code else None,
        customer_phone=str(phone) if phone else None,
    )
    data = found.get("data") or {}
    if not found.get("ok") or not data.get("found"):
        return turn.reply(
            turn.write(
                "Avise de forma educada que a reserva não foi encontrada com esses dados e ofereça fazer uma nova reserva.",
                "Não encontrei nenhuma reserva com esses dados. "
                "Confira o código RES-... ou faça uma nova reserva sem precisar de login.",
            )
        )

    facts, required = _status_text(data)
    reply = turn.write(
        "Responda em no máximo 3 linhas claras sobre o status real da reserva consultada, "
        "mantendo código, prazo restante ou retorno ao estoque. Não escreva link: o botão de pagar vai junto.",
        facts,
        required=required,
    )
    if data["status"] in {"active", "converted"}:
        reply = _with_link(reply, data)
    known = {"last_reservation_code": data["reservation_code"]}
    if data.get("customer_phone"):
        known["last_reservation_phone"] = data["customer_phone"]
    return turn.reply(reply, extracted_entities=turn.remember(**known))


def _status_text(data: dict[str, Any]) -> tuple[str, list[str]]:
    """O texto da situacao e o que nao pode sumir quando a IA reescrever."""
    status, code = data["status"], data["reservation_code"]
    product = f"{data['quantity']}x {data['product_name']}"
    order = data.get("order_number") or "-"
    total = str(data.get("total_amount", "0.00")).replace(".", ",")
    pickup = data.get("fulfillment") == "pickup"
    if status == "active" and pickup:
        return (
            f"Sua reserva {code} ({product}, R$ {total}) está ativa. O produto está separado para você retirar e "
            f"pagar na loja até {data['pickup_until']}. Depois desse dia, ele volta ao estoque."
        ), [code, data["pickup_until"]]
    if status == "active":
        minutes = max(1, int(data.get("remaining_minutes") or 1))
        return (
            f"Sua reserva {code} ({product}, R$ {total}) está ativa. "
            f"Restam cerca de {minutes} minuto(s) para pagar pelo site, senão o produto volta ao estoque. "
            "Você entra na sua conta ou faz o cadastro, informa o endereço e vê o frete."
        ), [code, str(minutes)]
    if status == "expired":
        missed = "sem a retirada" if pickup else "sem a confirmação do pagamento"
        return (
            f"Sua reserva {code} ({product}) expirou {missed} no prazo, e o produto já voltou ao estoque. "
            "Se quiser, posso fazer uma nova reserva para você agora."
        ), [code]
    if status == "completed":
        text = f"Sua reserva {code} ({product}) já está paga e concluída no pedido {order}."
        return text, [code] if order == "-" else [code, order]
    if status == "converted":
        return (
            f"Sua reserva {code} já tem o pedido {order} esperando o pagamento. "
            "Entre na sua conta para concluir."
        ), [code]
    return f"A reserva {code} ({product}) está com status: {status}.", [code]


# Reserva nova, em quantas mensagens o cliente precisar


def handle_reservation(turn: AgentTurn) -> dict[str, Any]:
    """Um passo por mensagem: produto, quantidade, retirar ou receber, contato. No fim, a reserva e o link."""
    draft: dict[str, Any] = dict(turn.memory.get("reservation_draft") or {})
    options = _wanted_products(turn, draft)
    if len(options) != 1:
        _note_customer(turn, draft)
        names = " / ".join(str(item["name"]) for item in options)
        draft["quantity"] = said_quantity(turn.message, product=names) or draft.get("quantity")
        return _ask_which_of(turn, draft, options) if options else _ask_which_product(turn, draft)
    product = options[0]
    if product["units"] <= 0:
        return _offer_in_stock(turn, product)
    if product["price"] is None:
        return _ask_team_for_price(turn, product)

    if _key(product) != draft.get("product"):
        # Trocou de produto no meio do caminho: a quantidade era do outro
        draft = {**draft, "product": _key(product), "quantity": draft.get("quantity") if not draft.get("product") else None}
    wanted = said_quantity(turn.message, answering=bool(turn.memory.get("asked_quantity")), product=str(product["name"]))
    draft["quantity"] = wanted or draft.get("quantity")
    _note_customer(turn, draft)
    if not draft["quantity"] or draft["quantity"] > min(product["units"], MAX_PER_RESERVATION):
        return _ask_quantity(turn, draft, product)
    if not draft.get("fulfillment"):
        return _ask_fulfillment(turn, draft, product)
    if draft["fulfillment"] == "pickup" and _is_unknown(turn):
        return _ask_login(turn, draft, product)
    if turn.runtime.llm is not None and _missing(draft):
        _note_with_ai(turn, draft)
    if _missing(draft):
        return _ask_missing(turn, draft, product)
    return _create(turn, draft, product)


def _key(product: Product) -> dict[str, Any]:
    """O bastante para reler o produto na proxima mensagem. O item da lista em PDF nao tem numero no banco."""
    return {key: product[key] for key in ("id", "sku", "name", "list_item") if product.get(key) is not None}


def _wanted_products(turn: AgentTurn, draft: dict[str, Any]) -> list[Product]:
    """De que produto ele fala. Mais de um: a loja pergunta qual."""
    if sku := extract_sku(turn.message):
        found = product_details(turn, sku)
        return [found] if found else []
    shown = list(turn.memory.get("shown_products") or [])
    named = named_in(shown, turn.message)
    chosen = draft.get("product")
    if chosen:
        other = [item for item in shown if item.get("sku") != chosen.get("sku")]
        named_other = [item for item in named if item in other]
        points = len(shown) == 1 and _THIS_ONE_RE.search(turn.message) is not None
        if len(named_other) == 1 and not named_in([chosen], turn.message):
            return _reread(turn, named_other)
        return _reread(turn, other if points and other else [chosen])
    if len(named) == 1:
        return _reread(turn, named)
    if len(shown) > 1 and (index := said_position(turn.message, len(shown))) is not None:
        return _reread(turn, [shown[index]])
    if product_words(without_name(turn.message)) and not named:
        # Forma de receber, telefone e nome tambem sao palavras: sem produto parecido, vale o da conversa
        if found := find_products(turn, turn.message):
            return found
    if named:
        return _reread(turn, named)
    last = turn.memory.get("last_product_id") or turn.memory.get("last_product_sku")
    if len(shown) == 1 or (shown and not last):
        return _reread(turn, shown)
    return [found] if last and (found := product_details(turn, last)) else _reread(turn, shown)


def _reread(turn: AgentTurn, products: list[dict[str, Any]]) -> list[Product]:
    return [found for item in products if (found := fresh(turn, item)) is not None]


def only_asks(turn: AgentTurn) -> bool:
    """No meio da reserva ele fez uma pergunta e nao respondeu o que faltava."""
    return (
        bool(turn.memory.get("reservation_in_progress"))
        and has_question(turn.message)
        and said_quantity(turn.message) is None
        and chosen_fulfillment(turn.message, answering=True) is None
        and extract_phone(turn.message) is None
        and extract_payment_method(turn.message) is None
        and "reserv" not in turn.message.lower()
    )


def pending_question(turn: AgentTurn) -> str:
    """O passo em que a reserva parou."""
    draft = turn.memory.get("reservation_draft") or {}
    name = (draft.get("product") or {}).get("name")
    if not name:
        return ""
    if not draft.get("quantity"):
        return f"E de {name}, quantas unidades você quer?"
    if not draft.get("fulfillment"):
        return f"Sobre {name}: {_CHOICE_QUESTION[0].lower()}{_CHOICE_QUESTION[1:]}"
    return f"Para terminar a reserva de {name}, falta: {', '.join(_missing(draft)).lower()}." if _missing(draft) else ""


def _note_customer(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """Anota como quer receber, nome, telefone e pagamento que vieram escritos na mensagem."""
    answering = bool(turn.memory.get("reservation_in_progress"))
    if chosen := chosen_fulfillment(turn.message, answering=answering):
        draft["fulfillment"] = chosen
    name = _customer_name(turn, answering=answering)
    phone = extract_phone(turn.message) or turn.memory.get("whatsapp_sender_phone")
    payment = extract_payment_method(turn.message)
    if name:
        draft["customer_name"] = name
    if phone and not draft.get("customer_phone"):
        draft["customer_phone"] = str(phone)
    if payment:
        draft["payment_method"] = payment


def _note_with_ai(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """A IA so preenche o que as regras nao acharam, e cada campo passa pela mesma conferencia."""
    fields = extract_json_fields_with_llm(
        runtime=turn.runtime,
        extraction_goal="Extraia dados informados pelo cliente para concluir uma reserva de produto.",
        state=turn.state,
        schema_hint=(
            '{"customer_name": "nome completo ou nome informado ou null", '
            '"customer_phone": "telefone/whatsapp com DDD ou null", '
            '"payment_method": "PIX, Cartão de Crédito, Cartão de Débito, Dinheiro ou Boleto ou null"}'
        ),
        include_history=bool(turn.memory.get("reservation_in_progress")),
    )
    name = str(fields.get("customer_name") or "").strip()
    if not draft.get("customer_name") and _is_name(name):
        draft["customer_name"] = name.title()
    if not draft.get("customer_phone") and (phone := plausible_phone(fields.get("customer_phone"))):
        draft["customer_phone"] = phone
    if not draft.get("payment_method") and (payment := fields.get("payment_method")):
        draft["payment_method"] = extract_payment_method(str(payment)) or str(payment).strip()


def _is_name(text: str) -> bool:
    return (
        2 <= len(text) <= 80
        and not any(char.isdigit() for char in text)
        and not any(word in _RESERVATION_NON_NAME_WORDS for word in text.lower().split())
    )


def _missing(draft: dict[str, Any]) -> list[str]:
    return [
        label
        for key, label in _REQUIRED.items()
        if not draft.get(key) and (key != "payment_method" or draft.get("fulfillment") == "pickup")
    ]


def _is_unknown(turn: AgentTurn) -> bool:
    return turn.runtime.tool_ctx.whatsapp_phone is None and turn.runtime.tool_ctx.user is None


def _keep_open(
    turn: AgentTurn, draft: dict[str, Any], product: Product, *, asked_quantity: bool = False
) -> dict[str, Any]:
    return turn.remember(
        reservation_in_progress=True,
        reservation_draft=draft,
        asked_quantity=asked_quantity,
        shown_products=[shown_entry(product)],
        **as_last_product(product),
    )


def _say(turn: AgentTurn, text: str) -> str:
    """Texto do codigo, sem IA: numero e formato saem sempre certos. A duvida de entrega ja respondida vai antes."""
    side_answer = turn.state.get("side_answer")
    return f"{side_answer}\n\n{text}" if side_answer else text


def _ask_quantity(turn: AgentTurn, draft: dict[str, Any], product: Product) -> dict[str, Any]:
    asked, units = draft.get("quantity"), product["units"]
    if not asked:
        text = f"{cards([product])}\n\nQuantas unidades você quer?"
    elif asked > units:
        only = "só 1 unidade" if units == 1 else f"{units} unidades"
        text = f"De {product['name']}, tenho {only} no estoque. Quantas você quer?"
    else:
        text = f"Consigo separar até {MAX_PER_RESERVATION} unidades por reserva. Quantas você quer?"
    draft = {**draft, "quantity": None}
    return turn.reply(_say(turn, text), extracted_entities=_keep_open(turn, draft, product, asked_quantity=True))


def _ask_which_of(turn: AgentTurn, draft: dict[str, Any], options: list[Product]) -> dict[str, Any]:
    text = f"Tenho estas opções:\n\n{cards(options, numbered=True)}\n\nQual delas você quer?"
    return turn.reply(
        _say(turn, text),
        extracted_entities=turn.remember(
            reservation_in_progress=True,
            reservation_draft={**draft, "product": None},
            asked_quantity=False,
            shown_products=[shown_entry(item) for item in options],
        ),
    )


def _ask_team_for_price(turn: AgentTurn, product: Product) -> dict[str, Any]:
    """A lista em PDF tem itens sem preco: ninguem reserva sem saber quanto custa."""
    return turn.reply(
        "",
        requires_human_handoff=True,
        handoff_reason=f"Cliente quer {product['name']}, que está sem preço na lista de estoque",
        handoff_priority="medium",
        handoff_message=f"{product['name']} está sem preço na nossa lista. Vou chamar um atendente para confirmar o valor.",
        extracted_entities=turn.remember(reservation_in_progress=False, reservation_draft={}, asked_quantity=False),
    )


def _ask_fulfillment(turn: AgentTurn, draft: dict[str, Any], product: Product) -> dict[str, Any]:
    """Uma pergunta so: o resto depende da resposta."""
    total = Decimal(str(product["price"])) * draft["quantity"]
    text = f"Certo: {draft['quantity']}x {product['name']}.\nTotal: {money(total)}\n\n{_CHOICE_QUESTION}"
    return turn.reply(_say(turn, text), extracted_entities=_keep_open(turn, draft, product))


def _ask_login(turn: AgentTurn, draft: dict[str, Any], product: Product) -> dict[str, Any]:
    """Retirada pelo chat do site. O pedido fica guardado e continua quando a pessoa voltar com a conta."""
    text = (
        "Para reservar e pagar na loja, entre na sua conta ou faça o cadastro. Depois é só me dizer aqui que já "
        "entrou, e eu separo o produto. Se preferir receber em casa, me avise.\n\nEntre na sua conta: /login"
    )
    return turn.reply(text, extracted_entities=_keep_open(turn, draft, product))


def _ask_which_product(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    reply = turn.write(
        "O cliente quer reservar, mas ainda não informou qual produto. "
        "Responda em 1 ou 2 linhas simpáticas perguntando qual produto ou SKU ele deseja.",
        "Posso reservar para você. Qual produto ou código (SKU) você quer?",
    )
    return turn.reply(
        reply, extracted_entities=turn.remember(reservation_in_progress=True, reservation_draft=draft)
    )


def _offer_in_stock(turn: AgentTurn, product: Product) -> dict[str, Any]:
    text = out_of_stock_text(turn, product, "Deseja reservar ou adicionar alguma dessas opções ao carrinho?")
    reply = text if product.get("available_on_request") else turn.write(
        "Informe com educação que o produto pedido está sem estoque no momento e sugira as alternativas mais baratas listadas.",
        text,
    )
    return turn.reply(
        reply, extracted_entities={"reservation_in_progress": False, "reservation_draft": {}, "asked_quantity": False}
    )


def _ask_missing(turn: AgentTurn, draft: dict[str, Any], product: Product) -> dict[str, Any]:
    missing, minutes = _missing(draft), reservation_minutes(turn.runtime)
    each = " cada" if draft["quantity"] > 1 else ""
    chosen = f"{draft['quantity']}x {product['name']} ({price_text(product['price'])}{each})"
    if draft["fulfillment"] == "pickup":
        facts, required = f"Vou separar {chosen} para você retirar e pagar na loja.", None
    else:
        facts, required = (
            f"Vou separar {chosen} por {minutes} minutos, o tempo para você pagar pelo site e receber em casa. "
            "Passou disso sem pagamento, o produto volta ao estoque."
        ), [str(minutes)]
    reply = turn.write(
        "Você é o atendente comercial da ALPHATRIX fechando uma reserva em NO MÁXIMO 3 linhas. "
        f"Faltam apenas: {missing}. Peça só o que falta.",
        f"{facts}\nPara reservar, me informe: {', '.join(missing)}.",
        required=required,
    )
    return turn.reply(reply, extracted_entities=_keep_open(turn, draft, product))


def _create(turn: AgentTurn, draft: dict[str, Any], product: Product) -> dict[str, Any]:
    name, phone = str(draft["customer_name"]), str(draft["customer_phone"])
    payment = draft.get("payment_method") if draft["fulfillment"] == "pickup" else None
    created = turn.use(
        "create_reservation",
        product_id=product["id"],
        list_item=product.get("list_item"),
        fulfillment=draft["fulfillment"],
        quantity=draft["quantity"],
        customer_name=name,
        customer_phone=phone,
        payment_method=payment,
    )
    known: dict[str, Any] = {"reservation_in_progress": False, "reservation_draft": {}, "asked_quantity": False}
    if not created.get("ok"):
        reason = str(created.get("error") or "").rstrip(".")
        return turn.reply(
            f"Não foi possível concluir a reserva: {reason}.", extracted_entities=turn.remember(**known)
        )
    data = created["data"]
    known.update(
        last_action="converted",
        last_completed_workflow="reservation",
        last_reservation_code=data["reservation_code"],
        last_reservation_phone=data.get("customer_phone") or phone,
        customer_name=name,
        **as_last_product(product),
    )
    return turn.reply(_confirmation(turn, data), extracted_entities=turn.remember(**known))


def _confirmation(turn: AgentTurn, data: dict[str, Any], opening: str = "Reserva confirmada.") -> str:
    code = data["reservation_code"]
    total = money(Decimal(str(data.get("total_amount") or "0.00")))
    facts = f"{opening}\nCódigo: {code}\nProduto: {data['quantity']}x {data['product_name']}\nTotal: {total}\n\n"
    if data.get("fulfillment") == "pickup":
        address = f" Endereço: {data['pickup_address']}." if data.get("pickup_address") else ""
        return turn.write(
            "Você é o atendente da ALPHATRIX confirmando a reserva em NO MÁXIMO 4 linhas curtas. O cliente retira e "
            f"paga na loja até {data['pickup_until']}. Informe o código {code} e a data. Não existe link.",
            f"{facts}O produto está separado para você retirar e pagar na loja até {data['pickup_until']}.{address}\n"
            "Leve o código. Depois desse dia, o produto volta ao estoque.",
            required=[code, data["pickup_until"]],
        )
    minutes = int(data.get("ttl_minutes") or reservation_minutes(turn.runtime))
    text = turn.write(
        "Você é o atendente da ALPHATRIX confirmando a reserva em NO MÁXIMO 4 linhas curtas. O cliente vai pagar pelo "
        f"site e receber em casa. Informe o código {code} e que o produto fica separado só por {minutes} minutos. "
        "Não escreva link: o botão de pagar vai junto.",
        f"{facts}O produto fica separado por {minutes} minutos para você pagar pelo site. Lá você entra na sua conta "
        "ou faz o cadastro, informa o endereço e vê o frete.\nSem o pagamento nesse prazo, o produto volta ao estoque.",
        required=[code, str(minutes)],
    )
    return _with_link(text, data)


# Mudou de ideia: retirar ou receber em casa


def change_fulfillment(turn: AgentTurn) -> dict[str, Any]:
    """Troca a opcao da reserva que ja existe, sem soltar o produto."""
    said = RESERVATION_CODE_RE.search(turn.message)
    code = said.group(0).upper() if said else str(turn.memory.get("last_reservation_code") or "")
    wanted = chosen_fulfillment(turn.message)
    if not code or wanted is None:
        return answer_reservation_lookup(turn)
    if wanted == "pickup" and _is_unknown(turn):
        return turn.reply(
            f"{PICKUP_NEEDS_ACCOUNT}. Depois é só repetir o pedido aqui, e eu troco a sua reserva.\n\n"
            "Entre na sua conta: /login"
        )
    changed = turn.use("change_reservation", reservation_code=code, fulfillment=wanted)
    if not changed.get("ok"):
        return turn.reply(f"Não consegui trocar a reserva. {changed.get('error')}")
    data = changed["data"]
    opening = "Troca feita." if data.get("changed") else "Sua reserva já está assim."
    return turn.reply(
        _confirmation(turn, data, opening), extracted_entities=turn.remember(last_reservation_code=code)
    )
