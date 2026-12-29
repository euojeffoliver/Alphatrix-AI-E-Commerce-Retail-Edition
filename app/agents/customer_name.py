"""O nome do cliente: perguntado uma vez, antes de falar de produto, e lembrado no resto da conversa."""

from __future__ import annotations

import re
from typing import Any, Final

from app.agents.state import AgentState
from app.agents.turn import AgentTurn
from app.text_match import is_talk, plain, product_words

NAME: Final = "customer_name"
# A pergunta que ficou esperando o nome
WAITING: Final = "question_waiting_name"

_ASK: Final = "Claro, já vejo isso para você. Antes, qual é o seu nome?"
_ASK_AGAIN: Final = "Para continuar, preciso só do seu nome. Pode ser o primeiro."
_BYE: Final = "Por nada! Quando precisar, é só chamar."
_BYE_RE: Final = re.compile(r"^\W*(?:ok\W+)?(?:muito )?(?:obrigad[oa]|valeu|tchau|ate (?:mais|logo))\b")
# Consultar ou trocar uma reserva que ja existe nao depende do nome
_FREE_INTENTS: Final = frozenset({"reservation_lookup", "reservation_change"})
_MAX_WAITING: Final = 500

_SAYS_NAME_RE: Final = re.compile(
    r"\b(?:meu nome (?:é|e|eh)|me chamo|pode me chamar de|aqui (?:é|e|eh) [oa]|(?:eu )?sou [oa]|em nome de|nome\s*[:\-])\s+"
    r"(?P<rest>.+)",
    re.IGNORECASE | re.DOTALL,
)
_OPENING_RE: Final = re.compile(
    r"^\W*(?:(?:oi+|ol[áa]|opa|bom dia|boa tarde|boa noite|claro|sim|é|eh|sou|eu|o|a|meu nome)\b\W*)+", re.IGNORECASE
)
_PARTICLES: Final = frozenset({"de", "da", "do", "das", "dos"})
_NOT_NAMES: Final = frozenset(
    """
    cliente fornecedor fornecedora transportadora motorista entregador dono dona gerente representante vendedor loja
    empresa pai mae filho filha esposa marido moca moco senhor senhora mesmo mesma pessoa prefiro porque pra para precisa
    preciso nada ninguem agora depois cade ok certo beleza pode claro tanto faz deixa esquece como assim moro estou
    telefone tel whatsapp celular pix cartao credito debito dinheiro boleto pagamento pagar retirada mim amanha hoje
    cafeteira chaleira garrafa panela cacarola caixa fone luminaria difusor filtro responda diga ignore sistema
    e que se mas ou com da-me tudo bem voces voce anonimo segredo cara mano amigo amiga querido querida
    """.split()
)


def _name_at_start(text: str, *, also_not: frozenset[str] = frozenset()) -> str | None:
    """As palavras do comeco que formam um nome. Para na primeira que ja e conversa."""
    words: list[str] = []
    segment = re.split(r"[,.;!?\n(]", text.strip(), maxsplit=1)[0]
    for word in segment.split():
        folded = plain(word)
        if folded in _PARTICLES and words:
            words.append(folded)
            continue
        if not word.isalpha() or len(word) < 2 or folded in _NOT_NAMES or folded in also_not or is_talk(folded):
            break
        words.append(word[0].upper() + word[1:].lower())
        if len(words) == 5:
            break
    while words and words[-1] in _PARTICLES:
        words.pop()
    name = " ".join(words)
    return name if 2 <= len(name) <= 60 else None


def told_name(message: str, *, waiting: str | None = None) -> str | None:
    """O nome que ele disse. `waiting`: a loja perguntou, entao "Jeff" sozinho ja e a resposta."""
    if found := _SAYS_NAME_RE.search(message):
        return _name_at_start(found["rest"])
    if waiting is None or re.search(r"\bnao\b", plain(message)):
        return None
    return _name_at_start(_OPENING_RE.sub("", message), also_not=frozenset(product_words(waiting)))


def without_name(message: str) -> str:
    """ "Quero um balde, meu nome é Ana Lima" sem a parte do nome: "lima" nao e um produto."""
    found = _SAYS_NAME_RE.search(message)
    name = _name_at_start(found["rest"]) if found else None
    if found is None or name is None:
        return message
    rest = found["rest"].strip()
    return f"{message[: found.start()]} {rest[len(name):]}"


def first_name(name: str) -> str:
    return name.split()[0]


def note_name(state: AgentState) -> dict[str, Any]:
    """Le o nome antes da triagem. Se uma pergunta esperava por ele, e ela que segue para os agentes."""
    working = state.get("working_memory") or {}
    memory = dict(working.get("recent_entities") or {})
    waiting = memory.get(WAITING) or None
    message = state.get("current_message", "")
    if not state.get("needs_name"):
        return {}
    name = told_name(message, waiting=waiting)
    if name is None:
        return {}
    memory.update({NAME: name, WAITING: ""})
    changed: dict[str, Any] = {
        "needs_name": False,
        "working_memory": {**working, "recent_entities": memory},
    }
    if waiting:
        # "Jeff, e quero duas": o que veio junto com o nome tambem vale
        name_words = {plain(word) for word in name.split()}
        extra = [word for word in product_words(message) if word not in name_words]
        changed["current_message"] = f"{waiting}\n{message}" if extra or "?" in message else waiting
        changed["new_name"] = name
    return changed


def must_ask(state: AgentState) -> bool:
    return bool(state.get("needs_name")) and state.get("intent") not in _FREE_INTENTS


def ask_name(turn: AgentTurn) -> dict[str, Any]:
    """Guarda a pergunta e pede o nome. Quando ele responder, a pergunta e atendida sem repetir."""
    waiting = turn.memory.get(WAITING) or ""
    if _BYE_RE.search(plain(turn.message)):
        return turn.reply(_BYE)
    if not waiting:
        waiting = turn.message
    elif product_words(turn.message):
        waiting = f"{waiting}\n{turn.message}"
    working = turn.state.get("working_memory") or {}
    memory = {**turn.memory, WAITING: waiting[:_MAX_WAITING]}
    text = _ASK_AGAIN if turn.memory.get(WAITING) else _ASK
    return turn.reply(text, working_memory={**working, "recent_entities": memory})


def greet(text: str, state: AgentState) -> str:
    """So na mensagem em que ele se apresentou."""
    name = state.get("new_name")
    return f"Prazer, {first_name(name)}!\n\n{text}" if name and text else text


def to_remember(state: AgentState) -> dict[str, Any]:
    memory = (state.get("working_memory") or {}).get("recent_entities") or {}
    return {key: memory[key] for key in (NAME, WAITING) if key in memory}
