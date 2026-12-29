"""O resultado em portugues simples, atualizado durante o teste."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import platform
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tests.fire.run import Fire

KINDS = {
    "page": "Vitrine e páginas", "cart": "Carrinho", "checkout": "Fechar pedido", "chat": "Conversa com a IA",
    "login": "Entrar com 2FA", "panel": "Painel", "staff": "Link da equipe", "refund": "Estorno", "attack": "Ataques",
}
_SHOPPING = ("page", "cart", "checkout")


def share(times: list[float], part: float) -> float:
    return sorted(times)[min(len(times) - 1, int(len(times) * part))] if times else 0.0


class Times(list[float]):
    """Guarda uma amostra: horas de medidas nao cabem inteiras na memoria."""

    LIMIT = 200_000

    def append(self, value: float) -> None:
        super().append(value)
        if len(self) > self.LIMIT:
            del self[::2]


@dataclass
class Stage:
    name: str
    began: float
    ended: float = 0.0
    rate: float = 0.0
    visits: int = 0
    turned_away: int = 0
    calls: int = 0
    bad: int = 0
    times: dict[str, Times] = field(default_factory=lambda: defaultdict(Times))
    steps: list[tuple[float, float, float, bool]] = field(default_factory=list)
    _mark: tuple[int, int, int, int, float] = (0, 0, 0, 0, 0.0)
    _step_times: dict[str, int] = field(default_factory=dict)

    def reset_step(self) -> None:
        self._mark = (self.visits, self.turned_away, self.calls, self.bad, time.monotonic())
        self._step_times = {k: len(self.times[k]) for k in _SHOPPING}

    def step(self) -> tuple[float, float, float]:
        visits, away, calls, bad, began = self._mark
        recent = [t for k in _SHOPPING for t in self.times[k][self._step_times.get(k, 0):]]
        if self.visits > visits and not recent:
            # Chegou gente e nenhuma pagina respondeu: a loja esta parada, nao rapida
            recent = [time.monotonic() - began]
        return (
            share(recent, 0.95),
            (self.bad - bad) / max(1, self.calls - calls),
            (self.turned_away - away) / max(1, self.visits - visits),
        )


@dataclass
class Moment:
    at: float
    stage: str
    rate: float
    times: dict[str, list[float]]
    bad: int
    memory: float
    cpu: float
    inside: int

    def __post_init__(self) -> None:
        # So o resumo fica guardado
        shopping = [t for k in _SHOPPING for t in self.times.get(k, [])]
        self.calls = sum(len(v) for v in self.times.values())
        self.typical, self.slow = share(shopping, 0.5), share(shopping, 0.95)
        self.times = {}

    def csv(self) -> str:
        return (f"{self.at:.0f};{self.stage};{self.rate:.1f};{self.calls};{self.bad};{self.typical:.3f};"
                f"{self.slow:.3f};{self.memory:.0f};{self.cpu:.0f};{self.inside}\n")


def _hours(seconds: float) -> str:
    return f"{int(seconds) // 3600}h{int(seconds) % 3600 // 60:02d}"


def _table(head: list[str], rows: list[list[Any]]) -> str:
    lines = [head, ["---"] * len(head), *rows]
    return "\n".join("| " + " | ".join(str(c) for c in line) + " |" for line in lines)


def write_report(fire: Fire, *, final: bool) -> None:
    done = fire.totals
    out = ["# Resultado do teste de fogo", ""]
    if not final:
        out += [f"**Em andamento:** {_hours(fire.elapsed())} de {_hours(fire.total)}. Este arquivo se atualiza sozinho.", ""]
    elif fire.checks:
        broken = [c for c in fire.checks if not c.ok]
        out += [f"**{'Todas as contas fecharam.' if not broken else f'{len(broken)} conferência(s) falharam.'}**", ""]
    if fire.stop_reason:
        out += [f"Terminou antes da hora: {fire.stop_reason}.", ""]
    out += [
        f"Computador: {platform.machine()}, {platform.system()}. Banco: {fire.seeded.db.dialect}. "
        "O gerador de clientes roda na mesma máquina e disputa o processador com a loja, "
        "então o limite real de um servidor só da loja tende a ser maior.",
        "", "## Movimento", "",
        _table(["O quê", "Quantidade"], [
            ["Pedidos à loja (páginas, cliques, avisos)", done["requests"]],
            ["Limite medido (95% em até 2 s e menos de 1% de erro)", f"{fire.limit:.1f} visitas por segundo"],
            ["Pedidos criados", done["orders"]], ["Pagos no Mercado Pago de mentira", done["paid"]],
            ["Abandonados sem pagar", done["abandoned"]], ["Sem link de pagamento", done["no_link"]],
            ["Fornecedores agendados", done["suppliers"]], ["Trocas abertas", done["exchanges"]],
            ["Clientes que pediram uma pessoa", done["called_a_person"]], ["Pagos com valor errado", done["wrong_amount"]],
            ["Compras recusadas (sem estoque, cupom esgotado, limite)", done["refused"]],
            ["Mensagens no WhatsApp", done["whatsapp"]], ["Situações mudadas pelo link da equipe", done["by_link"]],
            ["Estornos", done["refunds"]], ["Golpes tentados", sum(fire.attacked.values())],
        ]), "",
    ]
    if final:
        out += ["## As contas fecharam?", "", _table(["Conferência", "Resultado", "Detalhe"], [
            [c.name, "Passou" if c.ok else "**Falhou**", c.note if c.ok else f"{len(c.problems)}: {c.problems[0]}"]
            for c in fire.checks
        ]), ""]
        for check in fire.checks:
            if len(check.problems) > 1:
                out += [f"### {check.name}", "", *[f"- {p}" for p in check.problems[:25]], ""]
    elif fire.failed_midway:
        out += ["## Já falhou", "", *[f"- {n}: {d}" for n, d in fire.failed_midway.items()], ""]
    if fire.attacked:
        out += ["## Mal-intencionados", "", _table(["Golpe", "Tentativas", "Passaram"], [
            [name, tries, f"**{fire.broke_in[name]}**" if fire.broke_in[name] else 0]
            for name, tries in sorted(fire.attacked.items())
        ]), ""]
    out += ["## Fase por fase", "", _table(
        ["Fase", "Duração", "Visitas/s", "Não couberam", "Metade respondeu em", "95% em até", "Erros"],
        [[
            s.name, _hours((s.ended or fire.elapsed()) - s.began), f"{s.rate:.1f}", s.turned_away,
            f"{share(shop, 0.5):.2f} s", f"{share(shop, 0.95):.2f} s", f"{s.bad} de {s.calls}",
        ] for s in fire.stages for shop in [[t for k in _SHOPPING for t in list(s.times.get(k, []))]]],
    ), ""]
    climb = next((s for s in fire.stages if s.steps), None)
    if climb is not None:
        out += ["## Até onde a loja foi", "", _table(["Visitas/s", "95% em até", "Erros", "Aguentou?"], [
            [f"{r:.1f}", f"{slow:.2f} s", f"{errors:.1%}", "Sim" if good else "Não"] for r, slow, errors, good in climb.steps
        ]), ""]
    kinds: dict[str, list[float]] = defaultdict(list)
    for stage in fire.stages:
        for kind, times in list(stage.times.items()):
            kinds[kind] += list(times)
    out += ["## Tempo por tipo", "", _table(["Tipo", "Metade em", "95% em até", "Mais lento"], [
        [KINDS[k], f"{share(t, 0.5):.2f} s", f"{share(t, 0.95):.2f} s", f"{max(t):.2f} s"] for k, t in kinds.items() if t
    ]), ""]
    if fire.moments:
        alive = [m.memory for m in fire.moments if m.memory]
        out += ["## Memória da loja", "", f"Começou em {alive[0]:.0f} MB, terminou em {alive[-1]:.0f} MB, máximo de "
                f"{max(alive):.0f} MB. As duas quedas provocadas zeram a memória no meio do caminho." if alive else "", ""]
    if fire.unexpected:
        out += ["## Erros fora de hora", "", "Não conta o que falhou durante uma queda provocada.", "",
                _table(["Onde", "Vezes"], [[k, v] for k, v in fire.unexpected.most_common(20)]), ""]
    if fire.surprises:
        out += ["## Exemplos de erro 500", "", *[f"- `{s}`" for s in fire.surprises[:10]], ""]
    if final and fire.top_errors:
        out += ["## Erros no log da loja", "", _table(["Erro", "Vezes"], [[k.replace("|", "/"), v] for k, v in fire.top_errors]), ""]
    out += ["## Linha do tempo", "", *[f"- {e}" for e in fire.events], ""]
    (fire.folder / "RESULTADO.md").write_text("\n".join(out), encoding="utf-8")
