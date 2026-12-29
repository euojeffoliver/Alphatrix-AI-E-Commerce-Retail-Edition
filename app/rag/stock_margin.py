"""A loja mostra sempre 1 unidade a menos do que o saldo do PDF, para nao vender a ultima duas vezes."""

from __future__ import annotations

import re

# So o saldo diminui: em "CHAVE 3 PCS" o numero faz parte do nome do produto
_UNITS = r"(?:unidades?|unid\.?|un\.|pcs?|pe[cç]as?)"
_STOCK_LABEL_RE = re.compile(
    r"(?i)(\b(?:estoque(?:\s+(?:atual|dispon[ií]vel|total|f[ií]sico))?|qtd\.?|quantidade|saldo|dispon[ií]vel)\s*[:=\-]?\s*)(\d+)\b"
    r"(?!\s*(?:h\b|horas?|dias?|meses|anos?|%))"
)
_STOCK_UNITS_RE = re.compile(
    rf"(?i)(^\W*)(\d+)(?=\s*{_UNITS}(?:\W|$))|()\b(\d+)(?=\s*{_UNITS}\s+(?:em\s+estoque|dispon[ií]ve))"
)


def apply_inventory_safety_buffer(text: str, reserve_units: int = 1, *, category: str | None = None) -> str:
    """Subtrai a margem de seguranca (padrao: 1 unidade) uma unica vez por quantidade de estoque."""
    # Em Politicas e Regras um numero e regra da loja ("troca de ate 2 unidades"), nao saldo
    if not text or reserve_units <= 0 or category == "politicas":
        return text

    def _less(before: str, number: str) -> str:
        return f"{before}{max(0, int(number) - reserve_units)}"

    lines = []
    for line in text.split("\n"):
        reduced, found = _STOCK_LABEL_RE.subn(lambda m: _less(m[1], m[2]), line)
        if not found:
            reduced = _STOCK_UNITS_RE.sub(lambda m: _less(m[1] or "", m[2] or m[4]), line)
        lines.append(reduced)
    return "\n".join(lines)
