"""Agente de trocas: coleta numero do pedido, nome, pagamento, orienta pericia e encaminha ao setor."""

from __future__ import annotations

import re
from typing import Any

from app.agents.base import (
    extract_json_fields_with_llm,
    extract_payment_method,
    extract_phone,
    extract_sku,
    plausible_phone,
    store_clock_context,
    store_opening_hours,
)
from app.agents.fact_check import without_questions
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of
from app.timezone_utils import validate_store_visit_schedule_brasilia

# Os 7 dados sem os quais a troca nao segue para o setor, na ordem em que o cliente le
_REQUIRED = {
    "order_number": "Número do pedido",
    "customer_name": "Nome do cliente",
    "customer_phone": "Telefone / WhatsApp com DDD",
    "payment_method": "Forma de pagamento utilizada (ex.: PIX, Cartão de Crédito, Débito ou Dinheiro)",
    "product_description": "Qual produto deseja trocar",
    "observation": "Motivo da troca ou defeito apresentado",
    "preferred_schedule": "Dia e horário que pretende ir até a loja (horário de Brasília)",
}

# Compra que nao confere: o que apagar do rascunho para o cliente informar de novo
_WRONG_DATA = {
    "order_not_found": ("order_number", "order_id"),
    "order_not_eligible": ("order_number", "order_id"),
    "buyer_phone_mismatch": ("customer_phone",),
    "buyer_name_mismatch": ("customer_name",),
    "buyer_identity_mismatch": ("customer_name", "customer_phone"),
    "product_not_in_order": ("product_id", "product_description"),
}

# Palavras de um pedido de troca que nao servem para procurar o produto
_NOT_A_PRODUCT = {
    "quero", "queria", "gostaria", "preciso", "trocar", "troca", "solicitar",
    "pedido", "defeito", "pix", "nome", "cliente", "pagamento", "paguei",
    "forma", "numero", "número", "amanhã", "amanha", "hoje", "debito", "débito",
    "credito", "crédito", "cartao", "cartão", "dinheiro", "boleto", "motivo",
    "produto", "comprei", "veio", "com", "para", "posso", "aqui", "loja",
    "telefone", "whatsapp", "celular", "hora", "horas", "horario", "horário",
    "segunda", "terca", "terça", "quarta", "quinta", "sexta", "sabado", "sábado",
    "parou", "funciona", "esquenta", "liga", "quebrou", "quebrado", "avaria",
}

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
    r"\b((?!RES-|EXC-)[A-Z]{2,4}-\d{8}-[A-Z0-9]{4,8})\b|"
    r"#([A-Z0-9-]{3,24})",
    re.IGNORECASE,
)

_NAME_RE = re.compile(
    r"(?:me chamo|nome(?:\s+do\s+cliente)?\s*[:\-]?(?:\s*[ée](?=[\s:\-]))?\s*[:\-]?|cliente\s*[:\-]|sou\s+(?:o|a)\s)\s*"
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
    # Evita confundir horario (ex: 14:00) ou telefone com pedido; captura tambem AX-/PED-
    scrubbed = re.sub(r"\b\d{1,2}[:h]\d{0,2}\b", " ", text, flags=re.IGNORECASE)
    nums = re.findall(r"\b(?:AX|PED)-[A-Z0-9-]{4,24}\b|\b\d{4,7}\b", scrubbed, re.IGNORECASE)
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


# Palavra que aparece em frase e nao em nome: "e a jarra", "ela veio trincada", "tudo bem"
_SENTENCE_WORDS = {
    "é", "e", "a", "o", "as", "os", "um", "uma", "à", "às", "ao", "eu", "ela", "ele", "esse", "essa", "este", "esta",
    "isso", "está", "tá", "ta", "foi", "veio", "vem", "ficou", "tem", "são", "sao", "com", "sem", "pela", "pelo",
    "na", "no", "em", "por", "para", "pra", "meu", "minha", "vou", "posso", "pode", "ser", "ir", "não", "nao",
    "sim", "já", "ja", "só", "so", "oi", "olá", "ola", "bom", "boa", "dia", "tarde", "noite", "manhã", "manha",
    "tudo", "bem", "certo", "obrigado", "obrigada", "favor", "ok", "beleza",
}


def _looks_like_sentence(words: list[str]) -> bool:
    # "Joao e Maria" e "Maria de Souza e Silva" continuam nomes: o "e" sozinho so conta no comeco
    return any(w.lower() in _SENTENCE_WORDS and (w.lower() != "e" or i == 0) for i, w in enumerate(words))


def _extract_customer_name(text: str, *, only_if_said: bool = False) -> str | None:
    """`only_if_said`: ja existe um nome, e so troca se o cliente disser que esta dando o nome."""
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

    if only_if_said:
        return None
    # Tudo em uma mensagem so: "Nome Luiz, 1199999999, PIX"
    for part in re.split(r"[,;\n]+", text):
        cleaned = re.sub(r"^(?:nome(?:\s+do\s+cliente)?|cliente|(?:eu\s+)?sou)\b\s*[:\-]?\s*", "", part.strip(), flags=re.IGNORECASE).strip(" .:-")
        words = cleaned.split()
        if 1 <= len(words) <= 4 and all(w.isalpha() for w in words):
            if len(words) == 1 and not re.match(r"^(?:nome|cliente|meu)\b", part.strip(), re.IGNORECASE):
                continue
            if not any(w.lower() in _NON_NAME_WORDS for w in words) and not _looks_like_sentence(words):
                return " ".join(words).title()
    return None


def _extract_preferred_schedule(text: str) -> str | None:
    m = _SCHEDULE_RE.search(text)
    if not m:
        return None
    val = m.group(1).strip(" ,.-")
    return val if len(val) >= 2 else None


def _has_reason(text: str) -> bool:
    lower = text.lower()
    return any(cue in lower for cue in _REASON_CUES)


def _is_other_data(part: str) -> bool:
    return bool(
        _extract_order_number(part) or extract_phone(part) or extract_payment_method(part)
        or _extract_preferred_schedule(part) or _NAME_RE.search(part)
    )


def _extract_exchange_reason(text: str) -> str | None:
    if _EXCHANGE_GENERIC_START_RE.match(text or ""):
        return None
    exp = _EXPLICIT_REASON_RE.search(text or "")
    if exp:
        return exp.group(1).strip()
    if not _has_reason(text or ""):
        return None
    # So o motivo: pedido, nome, telefone, pagamento e horario ja tem linha propria no aviso
    parts = [p.strip(" .!?;,") for p in re.split(r"[;\n]+|[.,!?](?=\s|$)", text)]
    first = next((i for i, p in enumerate(parts) if _has_reason(p)), None)
    if first is None:
        return text.strip()[:240]
    kept = [p for p in parts[first:] if p and (_has_reason(p) or not _is_other_data(p))]
    return ", ".join(kept)[:240]


def make_exchange_node(runtime: AgentRuntime):
    """Cria o no de trocas: junta os dados, confere a compra e so entao encaminha ao setor."""

    def exchange_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("exchange", state, runtime)
        draft: dict[str, Any] = dict(turn.memory.get("exchange_draft") or {})
        _note_message(turn, draft)
        _note_photo(turn, draft)
        _note_product(turn, draft)
        if not draft.get("observation") and (reason := _extract_exchange_reason(turn.message)):
            draft["observation"] = reason
        if runtime.llm is not None and _missing(draft):
            _note_with_ai(turn, draft)

        closed = _drop_closed_hours(turn, draft)
        if refusal := _check_purchase(turn, draft):
            return _ask_right_data(turn, draft, refusal)
        if _missing(draft):
            return _ask_missing(turn, draft, closed)
        return _register(turn, draft)

    return exchange_node


def _missing(draft: dict[str, Any]) -> list[str]:
    return [label for key, label in _REQUIRED.items() if not draft.get(key)]


# O que a mensagem trouxe


def _note_message(turn: AgentTurn, draft: dict[str, Any]) -> None:
    told = without_questions(turn.message)
    phone = extract_phone(turn.message) or turn.memory.get("whatsapp_sender_phone")
    said = {
        "order_number": _extract_order_number(turn.message),
        "customer_name": _extract_customer_name(turn.message, only_if_said=bool(draft.get("customer_name"))),
        "customer_phone": str(phone) if phone else None,
        "payment_method": extract_payment_method(told),
        "preferred_schedule": _extract_preferred_schedule(told),
    }
    draft.update({key: value for key, value in said.items() if value})


def _note_photo(turn: AgentTurn, draft: dict[str, Any]) -> None:
    if turn.state.get("modality") != "image":
        return
    draft["photo_received"] = True
    if summary := (turn.state.get("media_context") or {}).get("summary"):
        draft["photo_summary"] = str(summary)[:200]


def _note_product(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """Pelo codigo, pelo "produto: ..." ou procurando no catalogo as palavras que sobram da mensagem."""
    sku = extract_sku(turn.message)
    if sku and not draft.get("product_id"):
        found = turn.use("get_product_details", identifier=sku)
        if found.get("ok"):
            _set_product(draft, found["data"])
        return
    if draft.get("product_description"):
        return
    if said := _EXPLICIT_PRODUCT_RE.search(turn.message):
        draft["product_description"] = said.group(1).strip()[:120]
        return
    words = [
        word
        for word in re.findall(r"[A-Za-zÀ-ÿ0-9-]+", turn.message)
        if len(word) >= 4 and word.lower() not in _NOT_A_PRODUCT and not word.isdigit()
    ]
    for word in words[:4]:
        if items := items_of(turn.use("search_products", query=word, limit=1)):
            _set_product(draft, items[0])
            return


def _set_product(draft: dict[str, Any], product: dict[str, Any]) -> None:
    draft["product_id"] = product["id"]
    draft["product_description"] = f"{product['name']} ({product['sku']})"


def _note_with_ai(turn: AgentTurn, draft: dict[str, Any]) -> None:
    """A IA so preenche o que as regras nao acharam, e cada campo passa por conferencia antes de entrar."""
    fields = extract_json_fields_with_llm(
        runtime=turn.runtime,
        extraction_goal=(
            "Extraia os dados informados pelo cliente para solicitação de troca de produto. "
            f"{store_clock_context(turn.runtime)}"
        ),
        state=turn.state,
        schema_hint=(
            '{"order_number": "codigo ou numero do pedido ou null", '
            '"customer_name": "apenas o nome do cliente (sem palavra Nome) ou null", '
            '"customer_phone": "telefone/whatsapp com DDD ou null", '
            '"payment_method": "PIX, Cartão de Crédito, Cartão de Débito, Dinheiro ou Boleto ou null", '
            '"product_description": "qual produto o cliente quer trocar ou null", '
            '"defect_observation": "motivo/defeito relatado para a troca ou null", '
            '"preferred_schedule": "dia e horario para levar a loja em Brasilia ou null"}'
        ),
        include_history=bool(turn.memory.get("exchange_in_progress")),
    )

    def text(key: str) -> str:
        return str(fields.get(key) or "").strip()

    order, product, reason = text("order_number"), text("product_description")[:120], text("defect_observation")[:240]
    read = {
        "order_number": order.upper() if len(order) <= 32 and any(char.isdigit() for char in order) else None,
        "customer_name": _clean_ai_name(text("customer_name")),
        "customer_phone": plausible_phone(text("customer_phone")),
        "payment_method": extract_payment_method(text("payment_method")) or text("payment_method"),
        "product_description": (
            product if product.lower() not in {"produto", "produto informado no pedido", "um produto"} else None
        ),
        "observation": reason if not _EXCHANGE_GENERIC_START_RE.match(reason) else None,
        "preferred_schedule": text("preferred_schedule")[:80],
    }
    draft.update({key: value for key, value in read.items() if value and not draft.get(key)})


def _clean_ai_name(raw: str) -> str | None:
    name = re.sub(r"^(?:nome(?:\s+do\s+cliente)?|cliente)\s*[:\-]?\s*", "", raw, flags=re.IGNORECASE).strip()
    if not 2 <= len(name) <= 80 or name.lower() in _NON_NAME_WORDS or any(char.isdigit() for char in name):
        return None
    return name.title()


# Conferencias antes de seguir


def _drop_closed_hours(turn: AgentTurn, draft: dict[str, Any]) -> str | None:
    """Loja fechada no horario pedido: tira do rascunho e devolve o aviso."""
    if not draft.get("preferred_schedule"):
        return None
    valid, warning = validate_store_visit_schedule_brasilia(
        str(draft["preferred_schedule"]), hours=store_opening_hours(turn.runtime)
    )
    if valid:
        return None
    del draft["preferred_schedule"]
    return warning


def _check_purchase(turn: AgentTurn, draft: dict[str, Any]) -> str | None:
    """Confere pedido, comprador e produto no banco. Devolve o motivo quando a compra nao bate."""
    if not draft.get("order_number"):
        return None
    checked = turn.use(
        "verify_exchange_order",
        order_number=str(draft["order_number"]),
        customer_name=draft.get("customer_name"),
        customer_phone=draft.get("customer_phone"),
        product_id=draft.get("product_id"),
        product_description=draft.get("product_description"),
    )
    if not checked.get("ok"):
        problem = str((checked.get("details") or {}).get("verification_error") or "")
        for key in _WRONG_DATA.get(problem, ()):
            draft.pop(key, None)
        return str(checked.get("error") or "Não foi possível validar sua compra para troca.")
    order = checked["data"]
    draft.update(order_id=order["order_id"], order_number=order["order_number"])
    draft.update({key: order[key] for key in ("product_id", "product_description") if order.get(key)})
    return None


# Respostas


def _ask_right_data(turn: AgentTurn, draft: dict[str, Any], refusal: str) -> dict[str, Any]:
    reply = turn.write(
        "Você é o atendente do setor de trocas da ALPHATRIX.\n"
        f"Explique em no máximo 2 linhas claras que não foi possível validar a compra pelos dados informados: {refusal} "
        "Peça o dado correto da compra real para continuar.",
        refusal,
    )
    return turn.reply(
        reply, extracted_entities=turn.remember(exchange_in_progress=True, exchange_draft=draft)
    )


def _ask_missing(turn: AgentTurn, draft: dict[str, Any], closed: str | None) -> dict[str, Any]:
    missing = _missing(draft)
    has_photo = bool(draft.get("photo_received"))
    started = has_photo or len(missing) < len(_REQUIRED)
    intro = closed or (
        "Anotado! Para finalizar e encaminhar sua troca, só falta:"
        if started
        else "Para encaminhar sua troca, me envie em uma mensagem:"
    )
    photo = "Foto do produto: anexada." if has_photo else "Se puder, envie foto do produto."
    reply = turn.write(
        "Você é o atendente do setor de trocas da loja ALPHATRIX respondendo em NO MÁXIMO 3 linhas curtas.\n"
        f"Dados que AINDA FALTAM: {missing}.\n"
        + (f"Aviso de horário de Brasília fora do expediente: {closed}\n" if closed else "")
        + "Peça apenas o que falta numa frase direta e lembre rapidamente: levar na embalagem original com nota fiscal para perícia.",
        f"{intro} {', '.join(missing)}.\n"
        f"{photo} Na loja, leve na embalagem original com nota fiscal para perícia.",
    )
    return turn.reply(
        reply, extracted_entities=turn.remember(exchange_in_progress=True, exchange_draft=draft)
    )


def _register(turn: AgentTurn, draft: dict[str, Any]) -> dict[str, Any]:
    """Com os 7 dados, abre o protocolo, avisa o setor e deixa o chamado para a equipe."""
    notes = [draft["observation"], f"Horário combinado: {draft['preferred_schedule']}"]
    if draft.get("photo_received"):
        seen = f" ({draft['photo_summary']})" if draft.get("photo_summary") else ""
        notes.append(f"Foto do produto anexada{seen}")
    registered = turn.use(
        "register_exchange_request",
        reason="Solicitação de troca — Perícia na loja",
        defect_description=draft["observation"],
        order_id=draft.get("order_id"),
        order_number=draft["order_number"],
        customer_name=draft["customer_name"],
        customer_phone=draft["customer_phone"],
        payment_method=draft["payment_method"],
        preferred_schedule=draft["preferred_schedule"],
        has_photo=bool(draft.get("photo_received")),
        product_id=draft.get("product_id"),
        product_description=draft["product_description"],
        notes=" | ".join(notes),
    )
    if not registered.get("ok"):
        return turn.reply(f"Não foi possível registrar a solicitação de troca no momento: {registered.get('error')}.")

    data = registered["data"]
    return turn.reply(
        _confirmation(turn, draft, data),
        extracted_entities=turn.remember(
            exchange_in_progress=False, exchange_draft={}, last_completed_workflow="exchange"
        ),
        requires_human_handoff=True,
        handoff_reason=(
            f"Troca {data['protocol']} | {draft['customer_name']} ({draft['customer_phone']}) "
            f"| Pedido {draft['order_number']} | {draft['payment_method']} | {draft['preferred_schedule']}"
        )[:200],
        handoff_priority="medium",
        execution_status="running",
    )


def _confirmation(turn: AgentTurn, draft: dict[str, Any], data: dict[str, Any]) -> str:
    told_team = int((data.get("staff_notification") or {}).get("wuzapi_sent_count") or 0)
    sent = "enviada no WhatsApp" if told_team > 0 else "encaminhada"
    lines = [
        f"Troca {data['protocol']} registrada e {sent} para o setor de trocas e estoque.",
        f"Pedido: {draft['order_number']} | Cliente: {draft['customer_name']} ({draft['customer_phone']}) "
        f"| Pagamento: {draft['payment_method']}",
        f"Produto: {data['product_description']}" if data.get("product_description") else "",
        f"Dia/horário para troca: {draft['preferred_schedule']}",
        "Foto do produto: anexada ao protocolo" if draft.get("photo_received") else "",
        f"Observação registrada: {draft['observation']}",
        "Leve na embalagem original com a nota fiscal para perícia técnica na loja.",
    ]
    return turn.write(
        "Você é o atendente do setor de trocas da loja ALPHATRIX confirmando a troca em NO MÁXIMO 3 linhas curtas.\n"
        f"wuzapi_sent_count={told_team} (só cite WhatsApp enviado à equipe se wuzapi_sent_count > 0).\n"
        "Confirme protocolo, horário na loja e avise: levar embalagem original com nota fiscal para perícia.",
        "\n".join(line for line in lines if line),
        required=[data["protocol"]],
    )
