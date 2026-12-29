"""Recusa senhas comuns, com ou sem numeros no fim, e senhas feitas com o nome ou e-mail da pessoa."""

from __future__ import annotations

import re
import unicodedata

# Palavras que lideram as listas de senhas vazadas, no Brasil e fora. "Senha2026!" vira "senha"
_COMMON_WORDS = frozenset(
    """
    a aa aaa ab abc abcd abcde abcdef abcdefg abcdefgh admin administrador administrator adobe
    alexandre amanda amor amorzinho ana anderson andre andrea angel anjo antonio apple asd asdf asdfg
    asdfgh asdfghjkl atletico bahia baseball batman beatriz bemvindo beleza biscoito botafogo brasil
    brazil bruna bruno cachorro camila carlos carolina cavalo changeme chelsea chocolate cliente
    computer corinthians cruzeiro daniel daniela deus deusefiel diego dragon eduardo
    empresa eu familia felicidade felipe fernanda fernando flamengo flamenguista flor fluminense
    football forever francisco freedom fuckyou futebol gabriel gabriela gato gmail google gremio guest
    guilherme gustavo hello hunter iloveyou inter internacional internet iphone jennifer jesus
    jesuscristo jessica joao jordan jorge jose juliana junior killer larissa leonardo letmein liberdade
    linda login loja loka loveme lucas luciana luiz lovely marcelo marcos maria mariana master mateus
    matrix melancia michael minhasenha monkey mudar mustang naruto natal nada neymar ninja nossasenha
    obrigado p pa palmeiras paloma pass passw password passwd patricia paulo pedro piranha pokemon
    princesa princess q qaz qazwsx qwe qwer qwert qwerty qwertyui qwertyuiop querty rafael raquel
    renata ricardo roberto rodrigo root samsung santos saopaulo sao secret segredo senha senhaforte
    senhasegura shadow sistema soccer sousa starwars sucesso summer sunshine superman suporte teamo test
    teste thiago tiago trabalho trustno user usuario vasco vendas victoria vida vitoria welcome whatever
    windows x xx xxx xxxx z zaq zaqxsw zxc zxcv zxcvb zxcvbn zxcvbnm
    """.split()
)
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})
_KEYBOARD_WALKS = ("1q2w3e", "q1w2e3", "1qaz2wsx", "zaq12wsx", "qwe123", "123qwe", "asd123", "abc123", "123abc", "a1b2c3")


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def is_common_password(password: str) -> bool:
    """A parte de letras da senha e uma palavra das listas de senhas vazadas?"""
    folded = _fold(password.strip())
    if any(folded.startswith(walk) for walk in _KEYBOARD_WALKS):
        return True
    core = re.sub(r"^[^a-z]+", "", folded)
    # Em "s3nh41234" nao da para saber onde a palavra acaba: tenta cada corte do final
    ends = range(len(re.sub(r"[^a-z]+$", "", core)), len(core) + 1)
    candidates = {core[:end] for end in ends} | {core[:end].translate(_LEET) for end in ends}
    return any(re.sub(r"[^a-z]", "", word) in _COMMON_WORDS for word in candidates)


def contains_personal_data(password: str, *, email: str = "", full_name: str = "") -> bool:
    """A senha e so o nome ou o e-mail da pessoa com numeros?"""
    letters = re.sub(r"[^a-z]", "", _fold(password))
    own = [re.sub(r"[^a-z]", "", _fold(email.split("@", 1)[0]))]
    own += [re.sub(r"[^a-z]", "", part) for part in _fold(full_name).split()]
    own.append(re.sub(r"[^a-z]", "", _fold(full_name)))
    return any(len(word) >= 3 and letters == word for word in own)


def validate_password(password: str, *, email: str = "", full_name: str = "") -> str:
    """Devolve a senha ou levanta ValueError com o motivo em portugues."""
    if is_common_password(password):
        raise ValueError("Esta senha é muito comum e fácil de adivinhar. Escolha outra.")
    if not (any(ch.isalpha() for ch in password) and any(ch.isdigit() for ch in password)):
        raise ValueError("A senha precisa ter pelo menos uma letra e um número.")
    if contains_personal_data(password, email=email, full_name=full_name):
        raise ValueError("Não use só o seu nome ou e-mail como senha. Escolha outra.")
    return password
