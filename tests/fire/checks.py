"""Contas que precisam fechar. Le o banco direto, sem passar pela loja que esta sendo testada."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Any

from sqlalchemy import select, text

from app.core.event_log import read_days
from app.database.models import NotificationDispatchLog
from app.services.staff_notifications import IN_DOUBT
from app.timezone_utils import now_brasilia
from tests.fire.setup import Seeded

# Duas quedas e um WhatsApp lento de proposito: cada um pode deixar alguns envios no meio
MAX_DOUBTS = 60


@dataclass
class Check:
    name: str
    problems: list[str]
    note: str = ""

    @property
    def ok(self) -> bool:
        return not self.problems


def stock(seeded: Seeded, received: dict[int, int]) -> Check:
    """Entrou menos vendido tem de dar o que sobrou, produto por produto."""
    with seeded.db.engine.connect() as db:
        # Um comando so: as duas somas olham o mesmo instante do banco
        rows = db.execute(text(
            "SELECT i.product_id, i.quantity_available, i.quantity_reserved,"
            " (SELECT COALESCE(SUM(oi.quantity), 0) FROM order_items oi JOIN orders o ON o.id = oi.order_id"
            "  WHERE oi.product_id = i.product_id AND o.status <> 'cancelled') FROM inventory i"
        )).all()
    first = {i.id: i.stock for i in [*seeded.items, seeded.last_item]}
    problems = [
        f"produto {pid}: entrou {first[pid] + received.get(pid, 0)}, vendeu {sold}, sobrou {left}"
        for pid, left, _held, sold in rows
        if first[pid] + received.get(pid, 0) - sold != left
    ]
    problems += [f"produto {pid}: saldo negativo" for pid, left, held, _sold in rows if left < 0 or held < 0]
    return Check("Estoque fecha, sem vender o que não tem", problems, f"{len(rows)} produtos conferidos")


def orders(seeded: Seeded) -> Check:
    with seeded.db.engine.connect() as db:
        wrong = db.execute(text(
            "SELECT o.order_number FROM orders o WHERE ABS(o.subtotal - (SELECT COALESCE(SUM(oi.quantity *"
            " oi.unit_price), 0) FROM order_items oi WHERE oi.order_id = o.id)) > 0.005"
        )).scalars().all()
        total = db.execute(text("SELECT COUNT(*) FROM orders")).scalar_one()
    return Check("Todo pedido tem itens e o valor bate", [f"{n}: soma dos itens diferente" for n in wrong],
                 f"{total} pedidos")


def coupons(seeded: Seeded) -> Check:
    with seeded.db.engine.connect() as db:
        rows = db.execute(text(
            "SELECT c.code, c.max_uses, COUNT(o.id) FROM coupons c LEFT JOIN orders o"
            " ON o.coupon_code = c.code AND o.status <> 'cancelled' GROUP BY c.code, c.max_uses"
        )).all()
    return Check("Cupom não passa do limite", [f"{c}: {used} usos de {top}" for c, top, used in rows if used > top],
                 f"{len(rows)} cupons relâmpago")


def payments(seeded: Seeded, world: dict[str, Any]) -> Check:
    """Todo dinheiro que o Mercado Pago recebeu precisa aparecer na loja, e nada alem disso."""
    with seeded.db.engine.connect() as db:
        rows = db.execute(text(
            "SELECT order_number, status, payment_status, total_amount FROM orders"
            " WHERE payment_method LIKE 'mercadopago%'"
        )).all()
        reviewed = set(db.execute(text(
            "SELECT reference_code FROM notification_dispatch_logs WHERE reference_code IS NOT NULL"
        )).scalars())
    paid: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for number, _pid, status, amount in world["payments"]:
        if status in {"approved", "refunded"}:
            paid[number].append((status, amount))
    problems, known = [], set()
    for number, status, payment, total in rows:
        known.add(number)
        right = [s for s, amount in paid.get(number, []) if Decimal(str(amount)) >= Decimal(str(total))]
        if right and payment not in {"paid", "refunded"}:
            problems.append(f"{number}: cliente pagou e o pedido está {status}/{payment}")
        elif right and status == "cancelled" and payment == "paid" and number not in reviewed:
            problems.append(f"{number}: pago, cancelado e ninguém foi avisado")
        elif not right and payment in {"paid", "refunded"}:
            problems.append(f"{number}: marcado como pago sem pagamento certo")
        elif "refunded" in right and payment != "refunded":
            problems.append(f"{number}: devolvido no Mercado Pago e ainda pago na loja")
    problems += [f"{n}: pagamento de pedido que não existe" for n in paid if n not in known]
    repeated = len(world["refunded"]) - len(set(world["refunded"]))
    if repeated:
        problems.append(f"{repeated} estornos em dobro")
    return Check("Dinheiro recebido bate com os pedidos", problems, f"{len(paid)} pagamentos, {world['refunds']} estornos")


def _in_doubt(seeded: Seeded) -> set[str]:
    """Avisos que podem ter saido na hora de uma queda: a loja mostra ao gestor e nao repete."""
    with seeded.db.session_factory() as db:
        rows = db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.status == "failed"))
        return {row.reference_code or "" for row in rows if row.error_message == IN_DOUBT}


def messages(seeded: Seeded, world: dict[str, Any]) -> list[Check]:
    with seeded.db.engine.connect() as db:
        paid = db.execute(text(
            "SELECT order_number FROM orders WHERE payment_status IN ('paid', 'simulated_paid')"
        )).scalars().all()
        # O que a loja gravou, e nao os avisos que ela diz ter mandado: um aviso esquecido tambem aparece
        created = {
            "exchange": db.execute(text("SELECT protocol FROM exchange_requests")).scalars().all(),
            "delivery_manager": db.execute(text("SELECT id FROM deliveries WHERE kind = 'delivery'")).scalars().all(),
            # A troca abre chamado sem aviso proprio, porque o setor de trocas ja recebeu o dela
            "human_handoff": db.execute(text(
                "SELECT id FROM human_handoffs WHERE reason NOT LIKE 'Troca EXC-%'"
            )).scalars().all(),
        }
    told, doubts = world["sector_told"], _in_doubt(seeded)
    missed = []
    for sector, numbers in created.items():
        arrived = {*told.get(sector, []), *(ref.removeprefix("ATD-").removeprefix("DEL-") for ref in doubts)}
        missed += [f"{sector} {number}: o gestor não foi avisado" for number in numbers if str(number) not in arrived]
        if not numbers:
            missed.append(f"{sector}: o teste não criou nenhum, então nada foi conferido")
    if not told.get("low_stock"):
        missed.append("estoque baixo: nenhum aviso chegou")
    silent = [f"{n}: pago e a equipe não foi avisada" for n in paid if n not in world["staff_told"] and n not in doubts]
    return [
        Check("A equipe recebe aviso de todo pedido pago", silent, f"{len(paid)} pedidos pagos"),
        Check("O gestor recebe trocas, recebimentos e chamados", missed,
              ", ".join(f"{sector} {len(refs)}" for sector, refs in sorted(told.items()))),
        Check("Nenhum aviso repetido", [f"{n}: {q} a mais" for n, q in world["repeated"].items()],
              f"{world['stats'].get('messages', 0)} mensagens"),
        Check("Entregador não vê produto nem valor", [f"{n}: vazou" for n in world["courier_leaks"]]),
    ]


def leftovers(seeded: Seeded) -> Check:
    """Depois que o movimento acaba, as filas precisam zerar."""
    waiting = {
        "avisos de pedido": "SELECT COUNT(*) FROM pending_order_notices",
        "mensagens de cliente sem resposta": "SELECT COUNT(*) FROM pending_inbound_messages",
        "mensagens esperando reenvio": "SELECT COUNT(*) FROM notification_dispatch_logs WHERE status = 'pending_retry'",
        "carrinhos travados": "SELECT COUNT(*) FROM carts WHERE status = 'converting'",
        "estornos sem fim": "SELECT COUNT(*) FROM payment_refunds WHERE status = 'processing'",
    }
    with seeded.db.engine.connect() as db:
        found = {name: db.execute(text(sql)).scalar_one() for name, sql in waiting.items()}
    with seeded.db.session_factory() as db:
        failed = db.scalars(select(NotificationDispatchLog).where(NotificationDispatchLog.status == "failed")).all()
        doubts = sum(row.error_message == IN_DOUBT for row in failed)
    found["mensagens que desistiram"] = len(failed) - doubts
    if doubts > MAX_DOUBTS:
        found["mensagens sem confirmação, mais do que as quedas explicam"] = doubts
    return Check("Filas vazias no final", [f"{q} {name}" for name, q in found.items() if q],
                 f"{doubts} mensagens sem confirmação, para o gestor conferir")


def waiting_now(seeded: Seeded) -> int:
    with seeded.db.engine.connect() as db:
        return sum(db.execute(text(sql)).scalar_one() for sql in (
            "SELECT COUNT(*) FROM pending_order_notices", "SELECT COUNT(*) FROM pending_inbound_messages",
            "SELECT COUNT(*) FROM notification_dispatch_logs WHERE status = 'pending_retry'",
            "SELECT COUNT(*) FROM payment_refunds WHERE status = 'processing'",
        ))


def database_file(seeded: Seeded) -> Check:
    if seeded.db.dialect != "sqlite":
        return Check("Banco inteiro", [], "PostgreSQL: conferência não se aplica")
    with seeded.db.engine.connect() as db:
        result = db.execute(text("PRAGMA integrity_check")).scalars().all()
        broken = db.execute(text("PRAGMA foreign_key_check")).all()
    return Check("Banco inteiro", [r for r in result if r != "ok"] + [str(tuple(b)) for b in broken[:20]])


def logs(seeded: Seeded, days: set[Any]) -> tuple[Check, list[tuple[str, int]]]:
    """Os selos do log, e os erros que a loja registrou, do mais comum para o mais raro."""
    lines = read_days(seeded.settings, days | {now_brasilia().date()})
    broken = [f"{line.time} {line.where}" for line in lines if line.seal == "changed"]
    seen: dict[str, int] = defaultdict(int)
    for line in lines:
        if line.level in {"ERROR", "CRITICAL"}:
            message = re.sub(r"\s*\(request_id=[^)]*\)", "", re.sub(r"AX-\d+-\w+", "*", line.message))
            seen[f"{line.where} {line.error or ''}: {message[:140]}"] += 1
    top = sorted(seen.items(), key=lambda kv: -kv[1])[:15]
    return Check("Log íntegro", broken[:20], f"{len(lines)} linhas"), top
