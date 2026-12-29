"""O que o codigo corrige na resposta sobre produto: reserva que nao existe e pergunta simples sem resposta."""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Final

from app.agents.knowledge_gap import GAP_MARKER, KNOWLEDGE_AGENTS
from app.agents.product_cards import cards, one_per_line
from app.agents.product_lookup import find_products, on_request_text, shown_entry
from app.agents.sales_reservation import pending_question
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn
from app.core.turn_trace import note_check
from app.text_match import plain, product_words

logger = logging.getLogger(__name__)

_CODE_RE: Final = re.compile(r"\bRES-[A-Z0-9-]{4,}", re.IGNORECASE)
_SAYS_RESERVED_RE: Final = re.compile(
    r"\breserva (?:(?:ja )?(?:foi|esta|ficou) )?(?:feita|confirmada|gerada|realizada|concluida|criada|registrada|garantida)\b"
    # "Separei uma opcao mais em conta" e sugestao, nao reserva
    r"|\b(?:reservei|separei)\b(?! (?:\w+ ){0,2}(?:opc|alternativa|sugest|modelo|produtos))|\b(?:ja )?(?:esta|ficou|foi) (?:reservad|separad)[oa]\b"
)
_RESERVATION_TOOLS: Final = frozenset({"create_reservation", "change_reservation", "check_reservation"})
# Pergunta sobre o produto em si: se a loja nao informou, so uma pessoa responde
_DETAIL_RE: Final = re.compile(
    r"\b(?:cor|cores|material|tamanho|medidas?|volts?|voltagem|bivolt|110|220|pesa|peso|serve|servem|compativel|funciona"
    r"|garantia|feit[oa]|diferenca|capacidade|litros?|dimens\w+|marca|composicao|validade|original|resiste\w*|usa|usar"
    r"|branc[oa]s?|pret[oa]s?|azu(?:l|is)|vermelh[oa]s?|verdes?|amarel[oa]s?|rosas?|rox[oa]s?|cinzas?|marrom|dourad[oa]s?"
    r"|pratead[oa]s?|lisa|aco|inox|plastico|vidro|madeira|aluminio)\b"
)
OFFER: Final = "Quer que eu separe para você? Se quiser, me diga quantas unidades."
_OFFER_MANY: Final = "Quer que eu separe alguma? Se quiser, me diga qual e quantas unidades."
_NONE_LEFT: Final = "No momento está sem estoque. Quer que eu procure outro produto?"


_ON_REQUEST_MANY: Final = "Quer encomendar algum? Me diga qual."


def with_offer(products: list[dict[str, Any]]) -> str:
    """Os cartoes e a pergunta que leva ao proximo passo."""
    if not any(item["units"] > 0 for item in products):
        wanted = [item for item in products if item.get("available_on_request")]
        if len(products) == 1 and wanted:
            return f"{cards(products)}\n\n{on_request_text(products[0])}"
        closing = _ON_REQUEST_MANY if wanted else _NONE_LEFT
    else:
        closing = _OFFER_MANY if len(products) > 1 else OFFER
    return f"{cards(products)}\n\n{closing}"


def no_fake_reservation(result: dict[str, Any], *, agent: str, state: AgentState) -> dict[str, Any]:
    """A IA ja inventou um codigo de reserva. So vale o que uma ferramenta criou ou o que a conversa ja tinha."""
    text = str(result.get("final_response") or "")
    before = len(state.get("tool_results") or [])
    used = [item for item in list(result.get("tool_results") or [])[before:] if isinstance(item, dict)]
    done = [item for item in used if item.get("ok") and item.get("tool") in _RESERVATION_TOOLS]
    memory = (state.get("working_memory") or {}).get("recent_entities") or {}
    known = json.dumps([[item.get("data") for item in done], memory.get("last_reservation_code")], default=str).upper()
    said = " ".join(
        str(item.get("content") or "") for item in state.get("messages") or [] if item.get("sender") == "user"
    )
    known += f" {said} {state.get('current_message', '')}".upper()
    invented = [code for code in _CODE_RE.findall(text) if code.upper() not in known]
    # Informacoes da operacao fala de pedido pronto e entregue: ali so o codigo inventado conta
    claims = (
        agent in KNOWLEDGE_AGENTS
        and _SAYS_RESERVED_RE.search(plain(text))
        and not done
        and not memory.get("last_reservation_code")
    )
    if not invented and not claims:
        return result
    logger.info("Resposta dizia que havia uma reserva que nao existe; trocada pelo texto do sistema")
    note_check("fixed")
    name = memory.get("last_product_name")
    question = f"Quantas unidades de {name} você quer?" if name else "Qual produto você quer reservar?"
    return {
        **result,
        "final_response": f"Ainda não fiz a sua reserva. {question}",
        "extracted_entities": {**(result.get("extracted_entities") or {}), "reservation_in_progress": True},
    }


def asks_only_price_or_stock(message: str) -> bool:
    return bool(product_words(message)) and _DETAIL_RE.search(plain(message)) is None


def answer_from_stock(
    result: dict[str, Any], *, agent: str, state: AgentState, runtime: AgentRuntime
) -> dict[str, Any]:
    """A IA nao respondeu "tem cafeteira?", mas a loja tem o produto: a resposta sai do estoque, sem IA."""
    message = state.get("current_message", "")
    if (
        agent not in KNOWLEDGE_AGENTS
        or GAP_MARKER not in str(result.get("final_response") or "")
        or not asks_only_price_or_stock(message)
    ):
        return result
    turn = AgentTurn(agent, state, runtime)
    products = find_products(turn, message)
    if not products:
        return result
    # No meio de uma reserva, a conversa volta para o produto que ele estava reservando
    pending = pending_question(turn) if turn.memory.get("reservation_in_progress") else ""
    note_check("fixed")
    logger.info("Pergunta de estoque respondida pelo codigo com %d produto(s)", len(products))
    return {
        **result,
        "final_response": f"{cards(products)}\n\n{pending}" if pending else with_offer(products),
        "tool_results": [*(result.get("tool_results") or []), *turn.tools],
        "extracted_entities": {
            **(result.get("extracted_entities") or {}),
            "shown_products": [shown_entry(item) for item in products],
        },
    }


def with_request_link(result: dict[str, Any], *, agent: str, state: AgentState) -> dict[str, Any]:
    """A IA citou um produto vendido sob encomenda e esqueceu o link: o codigo completa."""
    text = str(result.get("final_response") or "")
    if agent not in KNOWLEDGE_AGENTS or not text or GAP_MARKER in text or result.get("requires_human_handoff"):
        return result
    before = len(state.get("tool_results") or [])
    named: dict[Any, dict[str, Any]] = {}
    for used in list(result.get("tool_results") or [])[before:]:
        data = used.get("data") if isinstance(used, dict) and used.get("ok") else None
        for item in (data.get("items") or [data]) if isinstance(data, dict) else []:
            if isinstance(item, dict) and item.get("available_on_request") and plain(str(item["name"])) in plain(text):
                named[item["id"]] = item
    # Com varios na mesma resposta, o cliente ainda vai dizer qual quer
    if len(named) != 1 or "?encomendar=1" in text or "abra o produto no site" in text:
        return result
    return {**result, "final_response": f"{text}\n\n{on_request_text(next(iter(named.values())))}"}


def tidy(result: dict[str, Any], *, agent: str) -> dict[str, Any]:
    text = str(result.get("final_response") or "")
    if agent not in KNOWLEDGE_AGENTS or not text or GAP_MARKER in text:
        return result
    return {**result, "final_response": one_per_line(text)}
