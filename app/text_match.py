"""Compara o que o cliente escreveu com os nomes dos produtos: sem acento, no singular e com erro de digitacao."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from difflib import get_close_matches
import re
from typing import Final
import unicodedata

# Palavras da conversa, que nao sao nome de produto
_TALK: Final = frozenset(
    """
    tem temos tens teria quero queria quer querer gostaria preciso procuro procurar buscar vou vai vamos levar levo
    comprar compro pegar ficar fico reservar reserva reserve segurar separar separa separe adicionar colocar carrinho
    qual quais quanto quantos quantas custa custam preco precos valor valores estoque produto produtos item itens
    unidade unidades voce voces para pra pro por com sem uma uns umas das dos que como sobre loja vitrine site ver
    mostrar mostra disponivel disponiveis estao esta esse essa este isso aqui ali hoje agora ainda favor obrigado
    obrigada ola bom boa dia tarde noite oi sim nao meu minha meus minhas mais outro outra opcao opcoes tipo tipos
    alguma algum gostei mesmo mesma entao receber retirar casa entrega entregar cliente nome chamo sou alphatrix
    vende vendem ha tenho saber trabalha trabalham catalogo lista duas dois tres quatro cinco seis sete oito nove dez
    pode poderia manda mandar segura primeira primeiro segunda segundo terceira terceiro ultima ultimo ser fazer acho
    """.split()
)
_WORD_RE: Final = re.compile(r"[a-z0-9]+")


def plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def is_talk(word: str) -> bool:
    return word in _TALK


def singular(word: str) -> str:
    return word[:-1] if len(word) > 4 and word.endswith("s") else word


def product_words(text: str) -> list[str]:
    """O que na frase pode ser nome de produto: "vocês têm cafeteiras?" vira ["cafeteira"]."""
    words = [word for word in _WORD_RE.findall(plain(text)) if len(word) > 2 and word not in _TALK]
    return list(dict.fromkeys(singular(word) for word in words))


def vocabulary(texts: Iterable[str]) -> set[str]:
    return {singular(word) for text in texts for word in _WORD_RE.findall(plain(text)) if len(word) > 2}


def fix_typos(words: Iterable[str], known: Collection[str]) -> list[str]:
    """ "sufitie" vira "sulfite". So mexe em palavra que nao existe na loja e que comeca igual."""
    fixed = []
    for word in words:
        if len(word) > 4 and not any(word in other for other in known):
            alike = [other for other in known if other[0] == word[0] and abs(len(other) - len(word)) <= 2]
            word = next(iter(get_close_matches(word, alike, n=1, cutoff=0.8)), word)
        fixed.append(word)
    return list(dict.fromkeys(fixed))


def match_scores(words: list[str], texts: list[str]) -> list[float]:
    """Quanto cada texto combina com as palavras. Em "folha sulfite", sulfite e mais rara e pesa mais."""
    contents = [plain(text) for text in texts]
    seen = {word: sum(word in content for content in contents) for word in words}
    return [round(sum(1 / seen[word] for word in words if word in content), 6) for content in contents]


def has_all(words: Iterable[str], text: str) -> bool:
    content = plain(text)
    return all(word in content for word in words)
