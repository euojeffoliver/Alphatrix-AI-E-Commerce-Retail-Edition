"""O que o cliente diz quando quer comprar: a quantidade, "vou querer", "a segunda"."""

from __future__ import annotations

import re
from typing import Any, Final

from app.agents.product_lookup import named_in
from app.text_match import plain, singular

_WORDS: Final[dict[str, int]] = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7, "oito": 8,
    "nove": 9, "dez": 10, "onze": 11, "doze": 12, "quinze": 15, "vinte": 20,
}
_NUMBER: Final = rf"(\d{{1,3}}|{'|'.join(_WORDS)})"
_WITH_UNIT_RE: Final = re.compile(rf"\b{_NUMBER}\s*(?:unidades?|unid|un|x|pecas?|itens?|item)\b")
# "quero 2", "separa so uma". "Quero uma informacao" nao e quantidade
_AFTER_VERB_RE: Final = re.compile(
    r"\b(?:quero|querer|queria|coloc\w+|adicion\w+|inclu\w+|reserv\w+|separ\w+|segur\w+|levar|levo|pegar|pego"
    r"|comprar|manda|mandar|preciso de|fico com"
    rf"|so|apenas|somente|seriam?|sao|pode ser|me ve)\s+(?:so |apenas |somente |mais |as |os )?{_NUMBER}\b"
    r"(?!\s*(?:,\d|reserva|informac|duvida|atendente|pessoa|ajuda|pouco|vez|reais|real|opcao|desconto|produto\b|item\b))"
)
# "Quero um espremedor" nao diz quantos; "quero uma" e "quero so uma" dizem
_ARTICLE_RE: Final = re.compile(
    r"(?<!\bso )(?<!\bapenas )(?<!\bsomente )\buma? (?!unidades?\b|unid\b|un\b|pecas?\b|itens?\b|item\b"
    r"|e\b|para\b|pra\b|por\b|so\b|mesmo\b|del[ae]s\b|dess[ae]s\b|dest[ae]s\b)(?=\w)"
)
_NOT_A_COUNT_RE: Final = re.compile(
    r"\bres-\d{8}-\w+|\b[a-z]{2,5}-\w*\d\w*|r\$\s*[\d.,]+|\+?\(?\d[\d\s().-]{7,}\d|\d{1,2}[/:h]\d{0,2}"
)
_ORDINALS: Final[dict[str, int]] = {"primeir": 0, "segund": 1, "terceir": 2, "quart": 3, "quint": 4, "ultim": -1}

_NO_RE: Final = re.compile(r"\bnao (?:vou|quero|preciso|precisa|posso)\b|\bcarrinho\b|\bse eu\b|\?")
_SURE_RE: Final = re.compile(
    r"\b(?:vou|vamos) (?:querer|levar|ficar com)\b|\bquero (?:levar|ficar com)\b|\bfico com\b"
    r"|\bpode (?:separar|reservar|segurar)\b|\b(?:separa|reserva|segura) (?:para|pra) mim\b|\bme (?:ve|separa|reserva)\b"
)
_YES_RE: Final = re.compile(
    r"^(?:sim|isso|ess[ae] mesm[ao]|pode ser|pode|claro|quero|ok|fechado|beleza|bora|com certeza|manda)\b"
)
_POINTS_RE: Final = re.compile(rf"\bquero (?:ess[ae]s?|est[ae]s?|{_NUMBER})\b")
# A loja acabou de oferecer a reserva ou perguntar quantas
OFFER_RE: Final = re.compile(r"\breserv|\bsepar|\bquantas (?:unidades )?|\bquantidade")


def _value(raw: str) -> int | None:
    number = int(raw) if raw.isdigit() else _WORDS[raw]
    return number or None


def said_quantity(message: str, *, answering: bool = False, product: str = "") -> int | None:
    """Quantas unidades ele pediu. `answering`: a loja perguntou, entao um numero sozinho ja responde.

    `product`: em "retirar na loja 2 cafeteiras", o numero vem antes do nome do produto.
    """
    text = _NOT_A_COUNT_RE.sub(" ", plain(message))
    counted = _ARTICLE_RE.sub("", text)
    if found := _WITH_UNIT_RE.search(counted) or _AFTER_VERB_RE.search(counted):
        return _value(found[1])
    name = plain(product)
    for number, word in re.findall(rf"\b{_NUMBER} ([a-z]{{3,}})", counted):
        # "3 xicaras" e parte do nome "Cafeteira Italiana 3 Xicaras", e nao a quantidade
        if singular(word) in name and f"{number} {singular(word)}" not in name:
            return _value(number)
    if answering:
        numbers = re.findall(rf"\b{_NUMBER}\b", text)
        if len(numbers) == 1:
            return _value(numbers[0])
    return None


def said_position(message: str, count: int) -> int | None:
    """ "A segunda" ou "opção 2", entre as que a loja mostrou."""
    text = plain(message)
    for word, index in _ORDINALS.items():
        if re.search(rf"\b(?:[ao] )?{word}[ao]\b", text):
            return index if index < count else None
    found = re.search(r"\b(?:opcao|numero|item)\s*(\d)\b", text) or re.fullmatch(r"\W*(?:[ao] )?(\d)\W*", text)
    index = int(found[1]) - 1 if found else -1
    return index if 0 <= index < count else None


def wants_to_buy(message: str, memory: dict[str, Any], last_reply: str) -> bool:
    """Decidiu levar: daqui em diante quem conduz e o codigo, com quantidade, entrega e link."""
    text, shown = plain(message), list(memory.get("shown_products") or [])
    if _NO_RE.search(text):
        return False
    if _SURE_RE.search(text):
        return True
    if not shown:
        return False
    reply = plain(last_reply)
    offered = OFFER_RE.search(reply) is not None and "carrinho" not in reply
    if offered and (
        _YES_RE.search(text)
        or said_quantity(message, answering=True)
        or (len(shown) > 1 and said_position(message, len(shown)) is not None)
    ):
        return True
    wants = re.search(rf"\bquero (?:[ao]s? |{_NUMBER} )", text) is not None
    return _POINTS_RE.search(text) is not None or (wants and bool(named_in(shown, message)))
