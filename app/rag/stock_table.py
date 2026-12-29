"""Le a lista de estoque em PDF pela posicao das colunas.

No texto corrido o saldo pode sair colado no nome ("12UN16 43"). A posicao de cada pedaco na pagina
separa as colunas sem adivinhar, e cada produto vira uma linha: nome | Estoque: 16 | Preço: R$ 43,00.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

from pypdf import PdfReader

_HEADERS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    # Custo e o que a loja pagou: nunca entra na base que responde ao cliente
    ("cost", re.compile(r"custo|compra|margem|markup")),
    ("stock", re.compile(r"^(qtd|qtde|quant|estoque|saldo)")),
    ("price", re.compile(r"^(preco|valor|venda)")),
    ("name", re.compile(r"^(nome|produto|descri|item|mercadoria)")),
)
_THOUSANDS_RE: Final = re.compile(r"-?\d{1,3}(\.\d{3})+")
_X_TOLERANCE: Final = 5.0
Cell = tuple[float, str]


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).strip()


def _number(text: str) -> Decimal | None:
    raw = text.replace("R$", "").replace(" ", "")
    if "," in raw or _THOUSANDS_RE.fullmatch(raw):
        raw = raw.replace(".", "").replace(",", ".")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _money(value: Decimal) -> str:
    return f"R$ {value:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _page_rows(page: object) -> list[list[Cell]]:
    """Pedacos de texto da pagina, juntos por linha e da esquerda para a direita."""
    rows: dict[int, list[Cell]] = {}

    def visit(text: str, cm: list[float], tm: list[float], _font: object, _size: object) -> None:
        if text.strip():
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            rows.setdefault(round(y), []).append((x, " ".join(text.split())))

    page.extract_text(visitor_text=visit)  # type: ignore[attr-defined]
    return [sorted(cells) for cells in rows.values()]


def _columns(cells: list[Cell]) -> list[tuple[float, str]] | None:
    """As colunas, quando a linha e o cabecalho de uma lista de estoque."""
    found: list[tuple[float, str]] = []
    for x, text in cells:
        plain = _plain(text)
        kind = next((name for name, pattern in _HEADERS if len(plain) <= 30 and pattern.search(plain)), "other")
        found.append((x, kind))
    kinds = [kind for _, kind in found]
    return found if kinds.count("name") == 1 and kinds.count("stock") == 1 and kinds.count("price") <= 1 else None


def _product_line(cells: list[Cell], columns: list[tuple[float, str]]) -> str:
    """Uma linha com os nomes das colunas. O que nao e numero fica no texto, sem virar saldo nem preco."""
    text: list[str] = []
    numbers: dict[str, Decimal] = {}
    for x, value in cells:
        kind = next((name for start, name in reversed(columns) if start <= x + _X_TOLERANCE), columns[0][1])
        if kind == "cost":
            continue
        number = _number(value) if kind in ("stock", "price") and kind not in numbers else None
        if number is not None:
            numbers[kind] = number
        else:
            text.append(value)
    line = " ".join(text)
    if "stock" in numbers:
        # Saldo negativo e furo de contagem da loja: para o cliente, nao tem
        line += f" | Estoque: {max(0, int(numbers['stock']))}"
    if numbers.get("price", 0) > 0:  # Preco zero e falta de preco, nao produto gratis
        line += f" | Preço: {_money(numbers['price'])}"
    return line


def read_stock_pages(file_path: Path) -> dict[int, str] | None:
    """Texto de cada pagina (a partir de 0) ou None quando o PDF nao e uma lista de estoque."""
    reader = PdfReader(str(file_path))
    columns: list[tuple[float, str]] | None = None
    pages: dict[int, str] = {}
    for index, page in enumerate(reader.pages):
        if index and columns is None:
            return None  # O cabecalho vem na primeira pagina
        lines: list[str] = []
        for cells in _page_rows(page):
            header = _columns(cells)
            if header is not None:
                columns = header
                continue
            lines.append(_product_line(cells, columns) if columns else " ".join(text for _, text in cells))
        if lines:
            pages[index] = "\n".join(lines)
    return pages if columns else None
