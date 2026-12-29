"""Roda o teste de fogo: sobe a loja, manda os clientes, provoca as falhas e confere as contas.

    .venv/bin/python -m tests.fire.run

Cada visita chega na hora marcada, mesmo com a loja lenta, como acontece com cliente de verdade.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timedelta
import itertools
import json
import os
from pathlib import Path
import platform
import random
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any
from uuid import uuid4

from tests.fire.setup import ORDER_TTL_MINUTES, PASSWORD, STORE, STORE_PORT, WA_SECRET, WORLD, WORLD_PORT, Seeded, Shopper, seed

import aiohttp
from sqlalchemy import text

from app.database.base import utc_now
from app.database.models import Coupon
from app.services.totp_service import compute_totp
from app.timezone_utils import now_brasilia
from tests.fire import checks, villains
from tests.fire.report import Moment, Stage, write_report

ROOT = Path(__file__).resolve().parents[2]
MAX_AT_ONCE = 400
MIN_FREE_GB = 3
# Visitas por segundo no pico, no minimo
MIN_PEAK = 4.0
# Passou disto, a loja ja nao esta atendendo bem
SLOW_SECONDS, MAX_ERRORS = 2.0, 0.01
COUPON_USES, COUPON_BUYERS, LAST_ITEM_BUYERS = 10, 30, 50

# (nome, fatia do tempo, movimento em relacao ao que a loja aguenta; None = subir ate achar o limite)
STAGES: tuple[tuple[str, float, float | None], ...] = (
    ("Abertura", 0.04, 0.2),
    ("Subida até o limite", 0.16, None),
    ("Manhã normal", 0.10, 0.5),
    ("Pico do almoço", 0.14, 0.8),
    ("Tarde calma", 0.08, 0.4),
    ("Virada da Black Friday", 0.22, 1.0),
    ("Dobro do limite", 0.05, 2.0),
    ("Madrugada", 0.15, 0.6),
    ("Fechamento", 0.06, 0.1),
)
# Em que ponto do teste cada falha acontece e por quanto tempo (fatias do total)
FAULTS: tuple[tuple[float, float, str, dict[str, float], str], ...] = (
    (0.33, 0.012, "mp", {"down": 1}, "Mercado Pago fora do ar"),
    (0.38, 0.012, "wa", {"down": 1}, "WhatsApp fora do ar"),
    (0.46, 0.012, "mp", {"slow": 8}, "Mercado Pago lento (8 s)"),
    (0.60, 0.012, "ai", {"down": 1}, "IA fora do ar"),
    (0.64, 0.012, "wa", {"slow": 6}, "WhatsApp lento (6 s)"),
)
KILLS = (0.42, 0.66)
BACKUP_AT = 0.70

# Ondas em que os mal-intencionados atacam juntos: comeco e duracao
WAVES: tuple[tuple[float, float], ...] = ((0.27, 0.015), (0.56, 0.02), (0.77, 0.015))
VILLAINS, ATTACKERS_IN_A_WAVE = 20, 8


class Answer:
    __slots__ = ("status", "body")

    def __init__(self, status: int, body: bytes) -> None:
        self.status, self.body = status, body

    def json(self) -> Any:
        with suppress(ValueError):
            return json.loads(self.body)
        return {}


class Fire:
    def __init__(self, folder: Path, seeded: Seeded, hours: float, max_rate: float) -> None:
        self.folder, self.seeded, self.total, self.max_rate = folder, seeded, hours * 3600, max_rate
        self.http: aiohttp.ClientSession
        self.store: subprocess.Popen[bytes] | None = None
        self.world: subprocess.Popen[bytes] | None = None
        self.started = time.monotonic()
        self.stop = asyncio.Event()
        self.stop_reason = ""
        self.busy: set[int] = set()
        self.running: set[asyncio.Task[None]] = set()
        self.rate, self.limit = 1.0, 0.0
        self.received: dict[int, int] = defaultdict(int)
        self.stock_lock = asyncio.Lock()
        # Enquanto a loja ou um servico esta fora, recusa e esperada e nao conta como defeito
        self.excused: dict[str, float] = {}
        self.window: dict[str, list[float]] = defaultdict(list)
        self.window_bad = Counter[str]()
        self.moments: list[Moment] = []
        self.stages: list[Stage] = []
        self.stage = Stage("", 0.0)
        self.totals: Counter[str] = Counter()
        self.unexpected: Counter[str] = Counter()
        self.surprises: list[str] = []
        self.events: list[str] = []
        self.checks: list[checks.Check] = []
        self.failed_midway: dict[str, str] = {}
        self.days = {now_brasilia().date()}
        self.staff_cookie = ""
        # Os ultimos clientes sao os mal-intencionados; a vitima e uma conta que ninguem mais usa
        self.honest = seeded.shoppers[:-VILLAINS - 1]
        self.victim = seeded.shoppers[-VILLAINS - 1]
        self.villains = asyncio.Queue[Shopper]()
        for villain in seeded.shoppers[-VILLAINS:]:
            self.villains.put_nowait(villain)
        self.attacked: Counter[str] = Counter()
        self.broke_in: Counter[str] = Counter()

    # --- Tempo e anotacoes ---

    def elapsed(self) -> float:
        return time.monotonic() - self.started

    def clock(self) -> str:
        s = int(self.elapsed())
        return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"

    def note(self, what: str) -> None:
        self.events.append(f"{self.clock()} {what}")
        print(self.events[-1], flush=True)

    async def pause(self, seconds: float) -> bool:
        """Espera e diz se o teste continua."""
        with suppress(TimeoutError):
            await asyncio.wait_for(self.stop.wait(), max(0.0, seconds))
        return not self.stop.is_set()

    def excuse(self, name: str, seconds: float) -> None:
        self.excused[name] = max(self.excused.get(name, 0.0), time.monotonic() + seconds)

    def is_excused(self, kind: str) -> bool:
        now = time.monotonic()
        # O carrinho e a vitrine nao dependem de ninguem de fora
        relevant = {"store": True, "mp": kind in {"checkout", "refund"}, "ai": kind == "chat", "wa": kind in {"chat", "staff"}}
        return any(until > now and relevant[name] for name, until in self.excused.items())

    # --- Conversa com a loja ---

    async def call(
        self, kind: str, method: str, path: str, *, who: Shopper | None = None, cookie: str = "", **options: Any
    ) -> Answer:
        headers = {"X-Real-IP": who.ip if who else f"172.16.{random.randrange(250)}.{random.randrange(250)}"}
        headers |= options.pop("headers", {})
        cookies = f"alphatrix_session={who.token}; " if who else ""
        if cookies or cookie:
            headers["Cookie"] = cookies + cookie
        began, label = time.monotonic(), ""
        excused = self.is_excused(kind)
        try:
            async with self.http.request(method, STORE + path, headers=headers, allow_redirects=False, **options) as r:
                answer = Answer(r.status, await r.read())
        except (aiohttp.ClientError, TimeoutError, OSError) as exc:
            answer, label = Answer(0, b""), type(exc).__name__
        took = time.monotonic() - began
        self.totals["requests"] += 1
        self.window[kind].append(took)
        self.stage.times[kind].append(took)
        # Para quem ataca, ser barrado ou cortado e o certo; erro 500 continua sendo defeito
        refused = answer.status in (0, 429, 503) and kind != "attack"
        if refused or answer.status >= 500 and answer.status != 503:
            if excused or self.is_excused(kind):
                self.totals["excused"] += 1
            else:
                self.window_bad[kind] += 1
                self.stage.bad += 1
                self.unexpected[f"{method} {_shape(path)} → {answer.status or label}"] += 1
                if answer.status == 500 and len(self.surprises) < 40:
                    self.surprises.append(f"{self.clock()} {method} {_shape(path)}: {answer.body[-300:]!r}")
        self.stage.calls += 1
        return answer

    async def tell_world(self, path: str, data: dict[str, Any]) -> Any:
        async with self.http.post(WORLD + path, json=data) as r:
            return await r.json()

    async def ask_world(self, path: str) -> Any:
        async with self.http.get(WORLD + path) as r:
            return await r.json()

    # --- O que o cliente faz ---

    def item(self) -> Any:
        # Poucos produtos vendem muito, como em toda loja
        return self.seeded.items[min(int(random.paretovariate(0.9)) - 1, len(self.seeded.items) - 1)]

    async def browse(self, who: Shopper) -> None:
        guest = who if random.random() < 0.4 else None
        await self.call("page", "GET", "/", who=guest)
        for _ in range(random.randint(1, 3)):
            await asyncio.sleep(random.uniform(0.2, 1.2))
            item = self.item()
            if random.random() < 0.4:
                await self.call("page", "GET", "/api/v1/products", who=guest, params={"q": item.slug[-4:]})
            await self.call("page", "GET", f"/produto/{item.slug}", who=guest)

    async def fill_cart(self, who: Shopper) -> bool:
        ready = False
        for _ in range(random.choices((1, 2, 3), (70, 20, 10))[0]):
            item = self.item()
            await self.call("page", "GET", f"/produto/{item.slug}", who=who)
            put = {"product_id": item.id, "quantity": random.choices((1, 2), (85, 15))[0]}
            ready = (await self.call("cart", "POST", "/api/v1/cart/items", who=who, json=put)).status == 200 or ready
            await asyncio.sleep(random.uniform(0.1, 0.6))
        await self.call("page", "GET", "/checkout", who=who)
        return ready

    async def empty_cart(self, who: Shopper) -> None:
        cart = (await self.call("cart", "GET", "/api/v1/cart", who=who)).json()
        for line in cart.get("items", []):
            await self.call("cart", "PATCH", f"/api/v1/cart/items/{line['product_id']}", who=who, json={"quantity": 0})

    async def order(self, who: Shopper, method: str, *, taps: int = 1, **extra: Any) -> dict[str, Any] | None:
        pickup = method.startswith("pickup_")
        body = {
            "fulfillment_mode": "store_pickup" if pickup else "delivery", "customer_name": "Cliente de Teste",
            "customer_phone": who.phone, "payment_method": method,
            **({} if pickup else {"shipping_address": "Rua das Flores, 100 - Centro"}), **extra,
        }
        headers = {"Idempotency-Key": f"fire-{uuid4()}"}
        answers = await asyncio.gather(*(
            self.call("checkout", "POST", "/api/v1/checkout", who=who, json=body, headers=headers) for _ in range(taps)
        ))
        made = [a.json() for a in answers if a.status == 201]
        if len({m["order_number"] for m in made}) > 1:
            self.fail("Toque duplo", f"{who.email} saiu com dois pedidos no mesmo toque")
        if not made:
            self.totals["refused"] += 1
            return None
        self.totals["orders"] += 1
        return next((m for m in made if m.get("checkout_url")), made[0])

    async def buy(self, who: Shopper) -> None:
        if not await self.fill_cart(who):
            return
        made = await self.order(who, "mercadopago_checkout", taps=2 if random.random() < 0.1 else 1)
        if made is None:
            await self.empty_cart(who)
            return
        if not made.get("checkout_url"):
            # Sem o link do Mercado Pago ninguem consegue pagar: o pedido fica esperando, como na vida real
            self.totals["no_link"] += 1
            if not self.is_excused("checkout"):
                self.fail("Link de pagamento", f"{made['order_number']}: saiu sem link com o Mercado Pago no ar")
            return
        number, total = made["order_number"], float(made["total_amount"])
        await asyncio.sleep(random.uniform(0.3, 2.5))
        luck = random.random()
        if luck < 0.12:
            self.totals["abandoned"] += 1
            return
        if luck < 0.13:
            await self.tell_world("/__pay", {"order": number, "amount": 1.0, "status": "approved"})
            self.totals["wrong_amount"] += 1
            return
        if luck < 0.22:
            await self.tell_world("/__pay", {"order": number, "amount": total, "status": "rejected"})
            await asyncio.sleep(random.uniform(0.2, 1.0))
        await self.tell_world("/__pay", {"order": number, "amount": total, "status": "approved"})
        self.totals["paid"] += 1
        await self.call(
            "page", "GET", "/checkout/mercadopago/retorno", who=who, params={"order_number": number, "result": "success"}
        )

    async def pickup(self, who: Shopper) -> None:
        if await self.fill_cart(who) and await self.order(who, "pickup_pix") is None:
            await self.empty_cart(who)

    async def chat(self, who: Shopper) -> None:
        questions = ["Oi, tudo bem?", "Você tem item de carga 0003?", "Qual o prazo de entrega?", "Quero trocar um produto"]
        if random.random() < 0.5:
            session = f"fire-{uuid4().hex[:16]}"
            for question in random.sample(questions, 2):
                await self.call("chat", "POST", "/api/v1/chat/message", json={"message": question, "session_id": session})
                await asyncio.sleep(random.uniform(0.5, 1.5))
            return
        event = {
            "type": "Message",
            "event": {
                "Info": {"ID": uuid4().hex, "Chat": f"{who.phone}@s.whatsapp.net", "Sender": f"{who.phone}@s.whatsapp.net"},
                "Message": {"conversation": random.choice(questions)},
            },
        }
        self.totals["whatsapp"] += 1
        # O WhatsApp tambem entrega a mesma mensagem duas vezes de vez em quando
        for _ in range(2 if random.random() < 0.1 else 1):
            await self.call("chat", "POST", "/api/v1/webhooks/wuzapi", json=event, headers={"token": WA_SECRET})

    async def account(self, who: Shopper) -> None:
        await self.call("page", "GET", "/pedidos", who=who)
        await self.call("page", "GET", "/api/v1/orders", who=who)

    async def login(self, who: Shopper) -> None:
        credentials = {"email": who.email, "password": PASSWORD}
        fresh = {"headers": {"X-Real-IP": who.ip}}
        first = await self.call("login", "POST", "/api/v1/auth/login", json=credentials, **fresh)
        challenge = first.json().get("challenge_token")
        if challenge:
            code = compute_totp(who.totp, for_time=int(time.time()))
            await self.call("login", "POST", "/api/v1/auth/2fa/verify", json={"challenge_token": challenge, "code": code}, **fresh)

    JOURNEYS: tuple[tuple[str, int], ...] = (
        ("browse", 52), ("buy", 24), ("chat", 11), ("pickup", 5), ("account", 5), ("login", 3),
    )

    def fail(self, name: str, detail: str) -> None:
        if name not in self.failed_midway:
            self.note(f"FALHOU: {name}: {detail}")
        self.failed_midway.setdefault(name, detail)

    # --- Chegada dos clientes ---

    def free_shopper(self) -> Shopper | None:
        for _ in range(20):
            who = random.choice(self.honest)
            if who.id not in self.busy:
                return who
        return None

    def take(self, count: int) -> list[Shopper]:
        chosen = [s for s in random.sample(self.honest, len(self.honest)) if s.id not in self.busy][:count]
        self.busy.update(s.id for s in chosen)
        return chosen

    async def visit(self, name: str, who: Shopper) -> None:
        try:
            await getattr(self, name)(who)
        except (aiohttp.ClientError, TimeoutError, OSError, KeyError) as exc:
            self.totals["lost_visits"] += 1
            self.unexpected[f"visita {name}: {type(exc).__name__}"] += 1
        finally:
            self.busy.discard(who.id)

    async def arrivals(self) -> None:
        names, weights = zip(*self.JOURNEYS)
        due = time.monotonic()
        while not self.stop.is_set():
            due += random.expovariate(self.rate)
            if (wait := due - time.monotonic()) > 0:
                await asyncio.sleep(min(wait, 5))
            elif wait < -5:
                due = time.monotonic()
            who = self.free_shopper()
            self.stage.visits += 1
            if len(self.running) >= MAX_AT_ONCE or who is None:
                self.stage.turned_away += 1
                continue
            self.busy.add(who.id)
            task = asyncio.create_task(self.visit(random.choices(names, weights)[0], who))
            self.running.add(task)
            task.add_done_callback(self.running.discard)

    # --- As fases do dia ---

    async def day(self) -> None:
        for name, share, load in STAGES:
            self.stage = Stage(name, self.elapsed())
            self.stages.append(self.stage)
            self.note(f"Fase: {name}")
            if load is None:
                await self.climb(self.total * share)
            else:
                # Mesmo com limite baixo o dia e pesado: aqui importa se as contas fecham sob pressao
                await self.hold(self.total * share, max(1.0, max(self.limit, MIN_PEAK) * load), bursts=load == 1.0)
            self.stage.ended = self.elapsed()
            if self.stop.is_set():
                return

    async def hold(self, seconds: float, rate: float, *, bursts: bool) -> None:
        end = self.elapsed() + seconds
        while self.elapsed() < end and not self.stop.is_set():
            self.stage.rate = self.rate = rate
            if not await self.pause(min(240, end - self.elapsed())):
                return
            if bursts and self.elapsed() < end:
                self.rate = rate * 1.5
                await self.pause(min(60, end - self.elapsed()))

    async def climb(self, seconds: float) -> None:
        """Sobe um degrau por vez. O limite e o ultimo degrau em que todos foram bem atendidos."""
        steps, rate, failures = 14, 1.0, 0
        for _ in range(steps):
            self.stage.rate = self.rate = rate
            self.stage.reset_step()
            if not await self.pause(seconds / steps):
                return
            slow, errors, away = self.stage.step()
            good = slow <= SLOW_SECONDS and errors <= MAX_ERRORS and away <= MAX_ERRORS
            self.note(f"{rate:.1f} visitas/s: 95% das respostas em até {slow:.2f} s, {errors:.1%} de erro"
                      f"{'' if good else '  <- passou do limite'}")
            self.stage.steps.append((rate, slow, errors, good))
            if good:
                self.limit, failures = max(self.limit, rate), 0
                rate = min(rate * 1.3, self.max_rate)
            else:
                # Uma segunda chance no mesmo degrau: um soluco nao e o limite
                failures += 1
                if failures == 2:
                    rate, failures = max(1.0, self.limit * 0.9), 0
        self.limit = self.limit or 1.0
        self.note(f"Limite medido: {self.limit:.1f} visitas por segundo")

    # --- A equipe da loja ---

    async def staff(self) -> None:
        """Move os pedidos pelo painel e pelo link do WhatsApp, e devolve alguns pagamentos."""
        following = {"confirmed": "preparing", "preparing": "shipped", "shipped": "delivered"}
        last_refund = time.monotonic()
        while await self.pause(5):
            admin = self.seeded.admin
            await self.call("panel", "GET", "/api/v1/admin/orders", who=admin)
            for number, status in await asyncio.to_thread(self.open_orders):
                if self.stop.is_set():
                    return
                target = following[status]
                await self.call("panel", "PATCH", f"/api/v1/admin/orders/{number}/status", who=admin, json={"status": target})
            await self.staff_by_link()
            if time.monotonic() - last_refund > 90:
                last_refund = time.monotonic()
                await self.refund()

    def open_orders(self) -> list[Any]:
        with self.seeded.db.engine.connect() as db:
            return list(db.execute(text(
                "SELECT order_number, status FROM orders WHERE status IN ('confirmed', 'preparing', 'shipped')"
                " AND payment_status = 'paid' ORDER BY updated_at LIMIT 12"
            )).all())

    async def staff_by_link(self) -> None:
        waiting = await self.ask_world("/__staff")
        if not waiting["links"]:
            return
        number, link = random.choice(waiting["links"])
        path = link.removeprefix(STORE)
        by = {"headers": {"X-Real-IP": "10.255.0.1"}}
        if not self.staff_cookie:
            await self.call("staff", "POST", f"{path}/codigo", **by)
            code = (await self.ask_world("/__staff"))["code"]
            async with self.http.post(STORE + path + "/entrar", data={"code": code or ""}, allow_redirects=False, **by) as r:
                if (cookie := r.cookies.get("alphatrix_staff_device")) is not None:
                    self.staff_cookie = f"alphatrix_staff_device={cookie.value}"
            return
        await self.call("staff", "GET", path, cookie=self.staff_cookie, **by)
        # Dois toques no mesmo botao
        await asyncio.gather(*(
            self.call("staff", "POST", f"{path}/situacao", cookie=self.staff_cookie, data={"step": "preparing"}, **by)
            for _ in range(2)
        ))
        self.totals["by_link"] += 1

    async def sectors(self) -> None:
        """O que chega ao gestor: fornecedor agendando, cliente trocando e cliente pedindo uma pessoa."""
        for turn in itertools.count():
            if not await self.pause(25):
                return
            await (self.supplier, self.ask_for_a_person, self.exchange)[turn % 3]()

    async def supplier(self) -> None:
        day = (now_brasilia() + timedelta(days=random.randint(1, 60))).date().isoformat()
        slots = (await self.call("chat", "GET", "/api/v1/deliveries/slots", params={"date": day})).json()
        if not (free := slots.get("available_slots")):
            return
        session = f"fire-{uuid4().hex[:16]}"
        hello = {"message": "Sou fornecedor e quero agendar uma entrega de mercadoria", "session_id": session}
        await self.call("chat", "POST", "/api/v1/chat/message", json=hello)
        slot = random.choice(free)
        body = {
            "session_id": session, "target_date": day, "slot_time": slot[11:16],
            "company_name": "Fornecedor de Teste", "driver_name": "Motorista", "item_quantity": "3 caixas",
        }
        done = await self.call("chat", "POST", "/api/v1/deliveries/schedule", json=body)
        self.totals["suppliers"] += done.status == 200

    async def ask_for_a_person(self) -> None:
        say = {"message": "Quero falar com um atendente humano", "session_id": f"fire-{uuid4().hex[:16]}"}
        answer = (await self.call("chat", "POST", "/api/v1/chat/message", json=say)).json()
        self.totals["called_a_person"] += bool(answer.get("handoff_id"))

    async def exchange(self) -> None:
        def pick() -> Any:
            with self.seeded.db.engine.connect() as db:
                return db.execute(text(
                    "SELECT o.order_number, o.user_id, oi.product_name FROM orders o"
                    " JOIN order_items oi ON oi.order_id = o.id"
                    " WHERE o.payment_status = 'paid' AND o.status = 'delivered' ORDER BY o.id DESC LIMIT 1"
                )).first()

        if (bought := await asyncio.to_thread(pick)) is None:
            return
        phone = next(p.phone for p in self.seeded.shoppers if p.id == bought.user_id)
        visit = now_brasilia() + timedelta(days=1)
        while visit.weekday() > 4:
            visit += timedelta(days=1)
        session = f"fire-{uuid4().hex[:16]}"
        for said in (
            f"Quero trocar o {bought.product_name} do pedido {bought.order_number}, veio com defeito, não liga",
            f"Meu nome é Cliente de Teste, telefone {phone}, paguei com pix",
            f"Posso levar dia {visit:%d/%m} às 10h",
        ):
            answer = (await self.call("chat", "POST", "/api/v1/chat/message", json={"message": said, "session_id": session})).json()
            if any(r.get("tool") == "register_exchange_request" and r.get("ok") for r in answer.get("tool_results", [])):
                self.totals["exchanges"] += 1
                return

    async def refund(self) -> None:
        def pick() -> str | None:
            with self.seeded.db.engine.connect() as db:
                return db.execute(text(
                    "SELECT order_number FROM orders WHERE payment_status = 'paid' AND status = 'delivered'"
                    " ORDER BY id DESC LIMIT 1"
                )).scalar()

        number = await asyncio.to_thread(pick)
        if number is None:
            return
        body = {"code": compute_totp(self.seeded.admin.totp, for_time=int(time.time())), "reason": "Teste de fogo"}
        # Dois cliques em estornar ao mesmo tempo: o dinheiro so pode voltar uma vez
        both = await asyncio.gather(*(
            self.call("refund", "POST", f"/api/v1/admin/order-refunds/{number}", who=self.seeded.admin, json=body)
            for _ in range(2)
        ))
        self.totals["refunds"] += any(a.status == 200 for a in both)

    async def receive_goods(self) -> None:
        while await self.pause(30):
            async with self.stock_lock:
                for product_id in await asyncio.to_thread(self.low_items):
                    await self.receive(product_id, 150)

    def low_items(self) -> list[int]:
        with self.seeded.db.engine.connect() as db:
            return list(db.execute(text(
                "SELECT product_id FROM inventory WHERE quantity_available < 40 AND product_id <> :last"
            ), {"last": self.seeded.last_item.id}).scalars())

    async def receive(self, product_id: int, quantity: int) -> None:
        def add() -> None:
            with self.seeded.db.engine.begin() as db:
                db.execute(text(
                    "UPDATE inventory SET quantity_available = quantity_available + :q WHERE product_id = :p"
                ), {"q": quantity, "p": product_id})

        await asyncio.to_thread(add)
        self.received[product_id] += quantity

    # --- Provas especiais ---

    async def last_item_race(self) -> None:
        """Muita gente para uma unidade so."""
        item = self.seeded.last_item
        people = self.take(LAST_ITEM_BUYERS)
        try:
            async with self.stock_lock:
                def left() -> int:
                    with self.seeded.db.engine.connect() as db:
                        return db.execute(text("SELECT quantity_available FROM inventory WHERE product_id = :p"), {"p": item.id}).scalar_one()

                if (now := await asyncio.to_thread(left)) != 1:
                    await self.receive(item.id, 1 - now)
            await asyncio.gather(*(self.empty_cart(p) for p in people))
            put = {"product_id": item.id, "quantity": 1}
            await asyncio.gather(*(self.call("cart", "POST", "/api/v1/cart/items", who=p, json=put) for p in people))
            made = [m for m in await asyncio.gather(*(self.order(p, "simulated_pix") for p in people)) if m]
            self.totals["last_item_races"] += 1

            def with_it() -> list[str]:
                # O pedido pode ter saido so com o que ja estava no carrinho: vale o que foi gravado
                with self.seeded.db.engine.connect() as db:
                    sold = set(db.execute(text(
                        "SELECT o.order_number FROM orders o JOIN order_items oi ON oi.order_id = o.id"
                        " WHERE oi.product_id = :p"
                    ), {"p": item.id}).scalars())
                return [m["order_number"] for m in made if m["order_number"] in sold]

            winners = await asyncio.to_thread(with_it)
            if len(winners) > 1:
                self.fail("Último item", f"{len(winners)} pessoas compraram a mesma unidade: {', '.join(winners)}")
            elif not winners:
                self.note("Último item: ninguém conseguiu comprar nesta rodada")
            self.totals["last_item_sold"] += len(winners)
            await asyncio.gather(*(self.empty_cart(p) for p in people))
        finally:
            self.busy.difference_update(p.id for p in people)

    async def coupon_race(self) -> None:
        code = f"FIRE{int(self.totals['coupon_races']):04d}"

        def create() -> None:
            with self.seeded.db.session_factory() as db:
                db.add(Coupon(code=code, kind="fixed", value=5, max_uses=COUPON_USES, created_at=utc_now()))
                db.commit()

        await asyncio.to_thread(create)
        people = self.take(COUPON_BUYERS)
        try:
            await asyncio.gather(*(self.empty_cart(p) for p in people))
            await asyncio.gather(*(self.fill_cart(p) for p in people))
            made = [m for m in await asyncio.gather(*(self.order(p, "simulated_pix", coupon_code=code) for p in people)) if m]
            self.totals["coupon_races"] += 1
            if len(made) > COUPON_USES:
                self.fail("Cupom no limite", f"{len(made)} usos de {COUPON_USES}")
            await asyncio.gather(*(self.empty_cart(p) for p in people))
        finally:
            self.busy.difference_update(p.id for p in people)

    async def special_rounds(self) -> None:
        gap = max(20.0, self.total / 40)
        while await self.pause(gap):
            for race in (self.last_item_race, self.coupon_race):
                with suppress(aiohttp.ClientError, TimeoutError, OSError):
                    await race()

    # --- Mal-intencionados ---

    async def strike(self) -> None:
        name, attack = random.choice(villains.ATTACKS)
        villain = await self.villains.get()
        try:
            self.attacked[name] += 1
            if damage := await attack(self, villain):
                self.broke_in[name] += 1
                self.fail(f"Defesa: {name}", damage)
        except (aiohttp.ClientError, TimeoutError, OSError):
            pass
        finally:
            self.villains.put_nowait(villain)

    async def lone_attacks(self) -> None:
        """O dia todo sempre tem alguem tentando."""
        while await self.pause(random.uniform(4, 12)):
            await self.strike()

    async def wave(self, share: float, length: float) -> None:
        if not await self.at(share):
            return
        end = self.elapsed() + self.total * length
        self.note(f"Onda de ataques por {self.total * length:.0f} s")

        async def attacker() -> None:
            while self.elapsed() < end and not self.stop.is_set():
                await self.strike()

        await asyncio.gather(*(attacker() for _ in range(ATTACKERS_IN_A_WAVE)))
        self.note("Onda de ataques acabou")

    # --- Falhas provocadas ---

    async def at(self, share: float) -> bool:
        return await self.pause(self.total * share - self.elapsed())

    async def outage(self, share: float, length: float, name: str, how: dict[str, float], label: str) -> None:
        if not await self.at(share):
            return
        seconds = self.total * length
        self.excuse(name, seconds + 45)
        self.note(f"{label} por {seconds:.0f} s")
        await self.tell_world("/__fault", {"name": name, **how})
        await self.pause(seconds)
        await self.tell_world("/__fault", {"name": name})
        self.note(f"{label}: voltou")

    async def crash(self, share: float) -> None:
        if not await self.at(share) or self.store is None:
            return
        self.excuse("store", 60)
        self.note("Queda de energia: processo da loja morto no meio do movimento")
        self.store.kill()
        await asyncio.to_thread(self.store.wait)
        self.store = None
        began = time.monotonic()
        self.start_store()
        await self.wait_store()
        self.note(f"Loja de volta em {time.monotonic() - began:.1f} s")
        self.excused["store"] = time.monotonic() + 5

    async def backup(self) -> None:
        if not await self.at(BACKUP_AT) or self.seeded.db.dialect != "sqlite":
            return
        copy = self.folder / "copia_fire.db"

        def save() -> str:
            with sqlite3.connect(self.folder / "fire.db") as source, sqlite3.connect(copy) as target:
                source.backup(target, pages=2000, sleep=0.01)
                result = target.execute("PRAGMA integrity_check").fetchone()[0]
            for name in (copy, copy.with_name(copy.name + "-wal"), copy.with_name(copy.name + "-shm")):
                name.unlink(missing_ok=True)
            return str(result)

        began = time.monotonic()
        result = await asyncio.to_thread(save)
        self.note(f"Backup com a loja cheia: {time.monotonic() - began:.0f} s, cópia {'boa' if result == 'ok' else 'COM DEFEITO'}")
        if result != "ok":
            self.fail("Backup com a loja cheia", result[:200])

    # --- Medidas ---

    async def watch(self) -> None:
        """Uma linha por minuto. Se o disco apertar ou a loja cair sozinha, o teste para."""
        gap = min(60.0, max(10.0, self.total / 60))
        while await self.pause(gap):
            self.days.add(now_brasilia().date())
            times, self.window = self.window, defaultdict(list)
            bad, self.window_bad = self.window_bad, Counter()
            memory, cpu = await asyncio.to_thread(_usage, self.store.pid if self.store else 0)
            moment = Moment(self.elapsed(), self.stage.name, self.rate, dict(times), sum(bad.values()), memory, cpu, len(self.running))
            self.moments.append(moment)
            with (self.folder / "minutos.csv").open("a", encoding="utf-8") as out:
                out.write(moment.csv())
            if shutil.disk_usage(self.folder).free < MIN_FREE_GB * 1024**3:
                self.end(f"parei: menos de {MIN_FREE_GB} GB livres no disco")
            if self.store is not None and self.store.poll() is not None:
                self.fail("A loja ficou de pé", f"o processo caiu sozinho (código {self.store.returncode})")
                self.start_store()
                self.excuse("store", 60)

    async def audit(self) -> None:
        """Confere as contas com a loja funcionando: um erro aparece na hora em que nasce."""
        while await self.pause(max(30.0, self.total / 42)):
            async with self.stock_lock:
                for found in await asyncio.to_thread(
                    lambda: [checks.stock(self.seeded, self.received), checks.orders(self.seeded), checks.coupons(self.seeded)]
                ):
                    if not found.ok:
                        self.fail(found.name, found.problems[0])
            await asyncio.to_thread(write_report, self, final=False)

    # --- Ligar e desligar ---

    def _start(self, module: str, *args: str) -> subprocess.Popen[bytes]:
        log = (self.folder / f"{module}.saida.txt").open("ab")
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        return subprocess.Popen([sys.executable, "-m", f"tests.fire.{module}", *args], cwd=ROOT, stdout=log, stderr=log, env=env)

    def start_store(self) -> None:
        self.store = self._start("store", str(self.folder))

    async def wait_store(self, url: str = STORE + "/health", seconds: float = 60) -> None:
        for _ in range(int(seconds * 5)):
            with suppress(aiohttp.ClientError, TimeoutError, OSError):
                async with self.http.get(url) as r:
                    if r.status == 200:
                        return
            await asyncio.sleep(0.2)
        raise SystemExit(f"Não subiu: {url}. Veja a pasta {self.folder}")

    async def answers(self) -> bool:
        with suppress(aiohttp.ClientError, TimeoutError, OSError):
            async with self.http.get(STORE + "/health", timeout=aiohttp.ClientTimeout(total=5)) as r:
                return r.status == 200
        return False

    def end(self, reason: str) -> None:
        if not self.stop.is_set():
            self.stop_reason = reason
            self.note(reason)
            self.stop.set()

    async def drain(self) -> None:
        """Fecha a porta e espera as filas acabarem, como no fim do expediente."""
        self.stage = Stage("Depois de fechar", self.elapsed())
        self.stages.append(self.stage)
        if self.running:
            await asyncio.wait(self.running, timeout=60)
        began = time.monotonic()
        patience = max(120.0, min(1800.0, self.total / 14))
        while time.monotonic() - began < patience:
            world = await self.ask_world("/__summary")
            if not await self.answers():
                self.note("Portas fechadas e a loja ainda não responde")
            left = await asyncio.to_thread(checks.waiting_now, self.seeded)
            if not left and not world["hooks_waiting"]:
                break
            await asyncio.sleep(5)
        self.note(f"Filas esvaziadas em {time.monotonic() - began:.0f} s"
                  if not left and not world["hooks_waiting"] else f"Filas ainda com {left} itens depois de {patience:.0f} s")
        self.stage.ended = self.elapsed()

    async def final_checks(self) -> None:
        world = await self.ask_world("/__summary")
        (self.folder / "mundo.json").write_text(json.dumps(world), encoding="utf-8")

        def run() -> None:
            self.checks = [
                checks.stock(self.seeded, self.received), checks.orders(self.seeded), checks.coupons(self.seeded),
                checks.payments(self.seeded, world), *checks.messages(self.seeded, world),
                checks.leftovers(self.seeded), checks.database_file(self.seeded),
            ]
            log_check, self.top_errors = checks.logs(self.seeded, self.days)
            self.checks.append(log_check)

        await asyncio.to_thread(run)
        named = {c.name for c in self.checks}
        self.checks += [checks.Check(n, [d]) for n, d in self.failed_midway.items() if n not in named]
        for name, rounds in (("Último item", "last_item_races"), ("Cupom no limite", "coupon_races")):
            if name not in self.failed_midway:
                # Sem disputa, ou com o item encalhado em todas, nada foi provado
                idle = not self.totals[rounds] or (name == "Último item" and not self.totals["last_item_sold"])
                self.checks.append(checks.Check(name, ["ninguém disputou de verdade"] if idle else [], f"{self.totals[rounds]} disputas"))

    top_errors: list[tuple[str, int]] = []

    async def go(self) -> bool:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self.end, "parado por você")
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, limit_per_host=0),
            timeout=aiohttp.ClientTimeout(total=30), cookie_jar=aiohttp.DummyCookieJar(),
        ) as self.http:
            try:
                self.world = self._start("world")
                await self.wait_store(WORLD + "/__summary")
                self.start_store()
                await self.wait_store()
                self.started = time.monotonic()
                self.note("Loja aberta")
                helpers: list[Callable[[], Awaitable[None]]] = [
                    self.arrivals, self.staff, self.receive_goods, self.special_rounds, self.watch, self.audit, self.backup, self.sectors,
                    self.lone_attacks,
                ]
                tasks = [asyncio.create_task(self._keep(h)) for h in helpers]
                tasks += [asyncio.create_task(self.outage(*f)) for f in FAULTS]
                tasks += [asyncio.create_task(self.crash(k)) for k in KILLS]
                tasks += [asyncio.create_task(self.wave(*w)) for w in WAVES]
                await self.day()
                self.stop.set()
                self.note(self.stop_reason or "Portas fechadas")
                _done, late = await asyncio.wait(tasks, timeout=45)
                for task in late:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await self.drain()
                await self.final_checks()
                await asyncio.to_thread(write_report, self, final=True)
            finally:
                for process in (self.store, self.world):
                    if process is not None and process.poll() is None:
                        process.terminate()
                        try:
                            await asyncio.to_thread(process.wait, 20)
                        except subprocess.TimeoutExpired:
                            process.kill()
        return all(c.ok for c in self.checks)

    async def _keep(self, helper: Callable[[], Awaitable[None]]) -> None:
        """Um ajudante que tropeca volta ao trabalho; o tropeco fica no relatorio."""
        while not self.stop.is_set():
            try:
                await helper()
                return
            except (aiohttp.ClientError, TimeoutError, OSError):
                await self.pause(2)
            except Exception as exc:
                self.note(f"Defeito no próprio teste ({helper.__name__}): {type(exc).__name__}: {str(exc)[:200]}")
                await self.pause(5)


def _shape(path: str) -> str:
    """Junta os enderecos iguais: /produto/x e /produto/y contam como um so."""
    parts = path.split("?")[0].split("/")
    return "/".join("*" if any(c.isdigit() for c in p) and p != "v1" else p for p in parts)


def _usage(pid: int) -> tuple[float, float]:
    out = subprocess.run(["ps", "-o", "rss=,%cpu=", "-p", str(pid)], capture_output=True, text=True).stdout.split()
    return (int(out[0]) / 1024, float(out[1].replace(",", "."))) if len(out) == 2 else (0.0, 0.0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=5.0)
    parser.add_argument("--shoppers", type=int, default=3000)
    parser.add_argument("--max-rate", type=float, default=200.0, help="visitas por segundo")
    parser.add_argument("--folder", type=Path, default=None)
    args = parser.parse_args()
    if args.hours < ORDER_TTL_MINUTES / 60:
        print("Aviso: teste curto demais para ver pedidos sem pagamento vencendo.")
    for port in (STORE_PORT, WORLD_PORT):
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise SystemExit(f"A porta {port} está ocupada: já existe um teste de fogo rodando.")
    folder = (args.folder or ROOT / "data" / "fire" / datetime.now().strftime("%Y-%m-%d_%Hh%M")).resolve()
    folder.mkdir(parents=True, exist_ok=False)
    awake = None
    if platform.system() == "Darwin":
        # O computador nao dorme enquanto este processo viver
        awake = subprocess.Popen(["caffeinate", "-i", "-m", "-s", "-w", str(os.getpid())])
    print(f"Preparando a loja em {folder}", flush=True)
    fire = Fire(folder, seed(folder, shoppers=args.shoppers), args.hours, args.max_rate)
    try:
        passed = asyncio.run(fire.go())
    finally:
        if awake is not None:
            awake.terminate()
    print(f"\nRelatório: {folder / 'RESULTADO.md'}")
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
