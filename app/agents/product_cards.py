"""Como o produto aparece na conversa: nome, preco embaixo e estoque embaixo."""

from __future__ import annotations

from decimal import Decimal
import re
from typing import Any, Final

from app.services.order_messages import money

_LABEL_IN_THE_MIDDLE_RE: Final = re.compile(r"[ \t]*[|,;–—-]?[ \t]+(?=(?:Preço|Estoque)[ \t]*:)", re.IGNORECASE)
_UNITS_RE: Final = re.compile(r"(?im)^(estoque[ \t]*:[ \t]*)(\d+)[ \t]*(?:unidades?|unid\b\.?|un\b\.?)?(?:\(s\))?[ \t]*\.?$")
_PRICE_LINE_RE: Final = re.compile(r"(?im)^[ \t]*(?:preço|estoque)[ \t]*:")


def units_text(units: int) -> str:
    return "sem estoque" if units <= 0 else "1 unidade" if units == 1 else f"{units} unidades"


def price_text(price: Any) -> str:
    return "a confirmar com a loja" if price is None else money(Decimal(str(price)))


def card(name: str, price: Any, units: int, *, on_request: bool = False) -> str:
    stock = "sob encomenda" if on_request else units_text(units)
    return f"{name}\nPreço: {price_text(price)}\nEstoque: {stock}"


def cards(products: list[dict[str, Any]], *, numbered: bool = False) -> str:
    return "\n\n".join(
        card(
            f"{number}. {item['name']}" if numbered else str(item["name"]),
            item["price"],
            int(item["units"]),
            on_request=bool(item.get("available_on_request")),
        )
        for number, item in enumerate(products, start=1)
    )


def one_per_line(text: str) -> str:
    """ "Nome | Preço: R$ 9,00 | Estoque: 3 un." vira tres linhas, com um espaco entre os produtos."""
    lines: list[str] = []
    for raw in text.split("\n"):
        line = raw.strip()
        if "|" in line and re.search(r"R\$|estoque", line, re.IGNORECASE):
            parts = [part.strip() for part in line.split("|") if part.strip()]
            pieces = [f"Preço: {part}" if re.match(r"R\$", part) else part for part in parts]
        elif re.search(r"\bPreço[ \t]*:", line, re.IGNORECASE) and not _PRICE_LINE_RE.match(line):
            pieces = _LABEL_IN_THE_MIDDLE_RE.sub("\n", line).split("\n")
        else:
            pieces = [line]
        starts_card = len(pieces) > 1 and not _PRICE_LINE_RE.match(pieces[0])
        if starts_card and lines and _PRICE_LINE_RE.match(lines[-1]):
            lines.append("")
        lines += pieces
    clean = _UNITS_RE.sub(lambda found: f"{found[1]}{units_text(int(found[2]))}", "\n".join(lines))
    return re.sub(r"\n{3,}", "\n\n", clean).strip()
