"""Conferencia por regra em codigo: compara textos, sem chamar a IA e sem custo.

Duas perguntas: o campo que a IA extraiu esta no que o cliente escreveu? E a frase que a IA reescreveu traz
algum numero, link ou e-mail que nao estava nos fatos?
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any, Final
import unicodedata

_NUMBER_RE: Final = re.compile(r"\d+(?:[.,]\d+)*")
_THOUSANDS_RE: Final = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?")
_CONTACT_RE: Final = re.compile(r"https?://[^\s<>\"']+|www\.[^\s<>\"']+|[\w.+-]+@[\w-]+(?:\.[\w-]+)+", re.IGNORECASE)
# "Faltam 2 dados" nao e um fato da loja; "2 dias" e
_FACT_UNIT_RE: Final = re.compile(
    r"\s*(?:%|:\d|h\b|hora|min|dia|semana|m[eê]s|ano|un\b|unid|pe[cç]a|caixa|vez|parcela|x\b|reais|real\b)", re.IGNORECASE
)
_NUMBER_WORDS: Final[dict[str, str]] = {
    "uma": "1", "dois": "2", "duas": "2", "tres": "3", "quatro": "4", "cinco": "5", "seis": "6", "sete": "7",
    "oito": "8", "nove": "9", "dez": "10", "onze": "11", "doze": "12", "treze": "13", "quatorze": "14", "catorze": "14",
    "quinze": "15", "dezesseis": "16", "dezessete": "17", "dezoito": "18", "dezenove": "19", "vinte": "20",
    "trinta": "30", "quarenta": "40", "cinquenta": "50", "cem": "100", "meio-dia": "12", "meia-noite": "0",
}
_FILLERS: Final = frozenset({"com", "para", "por", "que", "dos", "das", "nao", "uma", "seu", "sua", "meu", "minha", "null"})
_RELATIVE_DAY_RE: Final = re.compile(
    r"\b(?:hoje|amanha|segunda|terca|quarta|quinta|sexta|sabado|domingo|semana|proxim\w+)\b"
)
_PAYMENTS: Final[dict[str, tuple[str, ...]]] = {
    "pix": ("pix",), "credito": ("credito",), "debito": ("debito",), "boleto": ("boleto",),
    "dinheiro": ("dinheiro", "especie"), "cartao": ("cartao",),
}
# Aqui a IA resume com outras palavras; nos demais campos ela tem que copiar
_SUMMARIES: Final = frozenset(
    {"product_description", "defect_observation", "stock_or_sales_experience", "position_applied", "address", "item_quantity"}
)


def _plain(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode()
    return plain.replace("meio dia", "meio-dia")


def _number(raw: str) -> str:
    """1.299,00 = 1299 = 1299.0, e 09 = 9."""
    if _THOUSANDS_RE.fullmatch(raw):
        raw = raw.replace(".", "")
    whole, _, cents = raw.replace(",", ".").partition(".")
    cents = cents.rstrip("0")
    return f"{whole.lstrip('0') or '0'}{f'.{cents}' if cents else ''}"


def numbers(text: str) -> set[str]:
    plain = _plain(text)
    written = {_number(raw) for raw in _NUMBER_RE.findall(plain)}
    return written | {digit for word, digit in _NUMBER_WORDS.items() if re.search(rf"\b{word}\b", plain)}


def _words(text: str) -> set[str]:
    return {
        word for word in re.findall(r"[a-z]+", _plain(text))
        if len(word) > 2 and word not in _FILLERS and word not in _NUMBER_WORDS
    }


def is_told(claim: str, text: str, *, share: float = 1.0) -> bool:
    """Os numeros todos e a maior parte das palavras do trecho estao no texto."""
    if numbers(claim) - numbers(text):
        return False
    words, told = _words(claim), {word[:4] for word in _words(text)}
    return not words or sum(word[:4] in told for word in words) >= share * len(words)


def _contact_text(text: str) -> str:
    """Em audio o e-mail chega como "ana arroba gmail ponto com"."""
    spoken = re.sub(r"\s+arroba\s+", "@", _plain(text))
    return re.sub(r"\s+ponto\s+", ".", spoken)


def _is_schedule_told(value: str, text: str) -> bool:
    """Dia pode vir de "amanha"; a hora tem que ter sido dita."""
    plain, said = _plain(text), numbers(text)
    hour = re.search(r"(?:\b|t)(\d{1,2})(?::\d{2}|\s*h)", _plain(value))
    if hour is not None:
        at = int(hour.group(1))
        # "3 da tarde" e 15h
        if not {str(at), str(at - 12)} & said:
            return False
    elif not re.search(r"\d", value):
        return is_told(value, text, share=0.5)
    day = re.search(r"\d{4}-\d{2}-(\d{2})|\b(\d{1,2})/\d{1,2}|\bdia (\d{1,2})", _plain(value))
    if day is None:
        return True
    return _number(next(found for found in day.groups() if found)) in said or bool(_RELATIVE_DAY_RE.search(plain))


def _is_field_told(name: str, value: str, text: str) -> bool:
    if name in {"scheduled_start", "preferred_schedule"}:
        return _is_schedule_told(value, text)
    if name == "payment_method":
        kinds = [words for kind, words in _PAYMENTS.items() if kind in _plain(value)]
        # Em "Cartao de Credito" quem precisa ter sido dito e "credito"
        return bool(kinds) and any(word in _plain(text) for word in kinds[0])
    if "phone" in name:
        digits = re.sub(r"\D", "", value)
        return bool(digits) and digits in re.sub(r"\D", "", text)
    if "email" in name:
        return _plain(value).replace(" ", "") in _contact_text(text)
    if name == "order_number":
        code = re.sub(r"[^a-z0-9]", "", _plain(value))
        return bool(code) and code in re.sub(r"[^a-z0-9]", "", _plain(text))
    return is_told(value, text, share=0.5 if name in _SUMMARIES else 1.0)


_ASKS: Final = (
    r"(?:at[ée]\s+|a\s+|em\s+|de\s+)?(?:qual|quais|que\s+(?:horas?|dias?|hor[áa]rio|endere[çc]o)|quant[oa]s?|voc[êe]s|vcs)\b"
)
# Tambem comecam uma resposta: "como caixa, 2 anos", "ha 3 anos trabalho com vendas"
_MAY_ASK: Final = r"(?:quando|onde|como|por\s*qu[eê]|a\s+loja|tem|t[êe]m|h[áa]|aceitam?|precisa)\b"
# No comeco da frase, depois de virgula ou depois de "e", "mas"
_BEFORE: Final = r"(?:^|,|\b(?:e|mas|ent[ãa]o|saber|sabe|oi|ol[áa]|dia|tarde|noite)\b)\W*"
_SURE_QUESTION_RE: Final = re.compile(rf"{_BEFORE}(?={_ASKS})", re.IGNORECASE)
_QUESTION_RE: Final = re.compile(rf"{_BEFORE}(?={_ASKS}|{_MAY_ASK})", re.IGNORECASE)
_SENTENCE_RE: Final = re.compile(r"[^.!?;\n]+(?:[.](?=\w)[^.!?;\n]*)*[.!?;\n]*")

# Sobra de "bom dia, qual..." e de "queria saber qual..."
_LEFTOVER_RE: Final = re.compile(r"^(?:oi|ol[áa]|bom|boa|eu|queria|quero|gostaria de|me)$", re.IGNORECASE)


def has_question(text: str) -> bool:
    """Pode haver uma duvida. Na mensagem de WhatsApp o "?" costuma faltar."""
    return "?" in text or any(_QUESTION_RE.search(part.strip()) for part in _SENTENCE_RE.findall(text))


def without_questions(text: str) -> str:
    """O que o cliente informou, sem o que ele perguntou: "que horas fecham no sabado?" nao marca visita no sabado."""
    kept = []
    for part in _SENTENCE_RE.findall(text):
        sentence = part.strip()
        # Sem o "?", so sai o que com certeza e pergunta: dado perdido o cliente teria de repetir
        asked = (_QUESTION_RE if "?" in sentence else _SURE_QUESTION_RE).search(sentence)
        kept.append(_LEFTOVER_RE.sub("", sentence[: asked.start()].strip(" ,")) if asked else sentence)
    return " ".join(piece.strip(" ,") for piece in kept if piece.strip(" ,"))


def keep_told_fields(fields: Mapping[str, Any], text: str) -> dict[str, Any]:
    """So os campos com origem no que o cliente escreveu. O que cai volta a ser perguntado."""
    return {name: value for name, value in fields.items() if value and _is_field_told(name, str(value), text)}


def invented_details(reply: str, sources: Iterable[str]) -> list[str]:
    """Numeros, links e e-mails da resposta que nao aparecem em nenhuma das fontes."""
    source = "\n".join(sources)
    known, digits = numbers(source), re.sub(r"\D", "", source)
    lower_source = source.lower()
    found = [
        contact for raw in _CONTACT_RE.findall(reply)
        if (contact := raw.rstrip(".,;:!?)")).lower() not in lower_source
    ]
    around = _CONTACT_RE.sub(" ", reply)
    for match in _NUMBER_RE.finditer(around):
        raw, value = match.group(), _number(match.group())
        if value in known or (len(raw) >= 4 and re.sub(r"\D", "", raw) in digits):
            continue
        before = around[: match.start()].rstrip()
        # Os minutos de "10:00", quando a loja escreveu "10h"
        if value == "0" and before.endswith(":"):
            continue
        money = before.endswith("R$")
        if len(value) == 1 and not money and not _FACT_UNIT_RE.match(around, match.end()):
            continue
        # "2 da tarde" para um horario de 14h
        if value.isdigit() and int(value) < 12 and str(int(value) + 12) in known and not money:
            continue
        found.append(raw)
    return found


def drop_sentences(text: str, details: Iterable[str]) -> str:
    """Tira so as frases com o dado inventado."""
    wrong = re.compile("|".join(rf"(?<!\d){re.escape(detail)}(?!\d)" for detail in details))
    lines = []
    for line in text.splitlines():
        kept = [part for part in re.split(r"(?<=[.!?])\s+", line) if not wrong.search(part)]
        lines.append(" ".join(kept))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
