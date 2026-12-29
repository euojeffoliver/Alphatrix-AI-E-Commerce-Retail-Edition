"""O lado de fora da loja: Mercado Pago, WhatsApp e IA de mentira, que atrasam, repetem e caem."""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import hmac
import itertools
import random
import re
import time
from typing import Any
from uuid import uuid4

import aiohttp
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import uvicorn

from tests.fire.setup import (
    COURIER_PHONE,
    HOOK_SECRET,
    PRODUCT_WORD,
    SECTOR_PHONES,
    SELLER,
    STAFF_PHONE,
    STORE,
    WORLD_PORT,
)

app = FastAPI()
_ids = itertools.count(100000)
_LINK = re.compile(r"https?://\S+")
_ORDER = re.compile(r"AX-\d{8}-[0-9A-F]+")
# Espera entre as novas tentativas de um aviso de pagamento que a loja nao aceitou
_RETRIES = (2, 5, 15, 30, 60, 120, 300, 600)

payments: dict[str, dict[str, Any]] = {}
by_order: dict[str, list[str]] = defaultdict(list)
refunds: dict[str, dict[str, Any]] = {}
faults: dict[str, dict[str, float]] = {n: {"down": 0, "slow": 0} for n in ("mp", "wa", "ai")}
staff_told: Counter[str] = Counter()
repeated: Counter[str] = Counter()
replies: Counter[str] = Counter()
# O numero de cada troca, agendamento e chamado que chegou ao gestor, e quantos avisos de estoque baixo
sector_told: dict[str, list[str]] = defaultdict(list)
_REFERENCE = re.compile(r"^(?:Protocolo|Agendamento|Chamado): (\S+)", re.MULTILINE)
_SECTORS = {phone: sector for sector, phone in SECTOR_PHONES.items()}
stats: Counter[str] = Counter()
links: dict[str, str] = {}
last_code: dict[str, str] = {}
courier_leaks: list[str] = []
_seen: set[bytes] = set()
_tasks: set[asyncio.Task[None]] = set()


async def _fault(name: str) -> JSONResponse | None:
    if faults[name]["slow"]:
        await asyncio.sleep(faults[name]["slow"])
    if faults[name]["down"]:
        stats[f"{name}_refused"] += 1
        return JSONResponse({"error": "fora do ar"}, status_code=503)
    return None


# --- Mercado Pago ---


@app.post("/checkout/preferences")
async def preference(request: Request) -> JSONResponse:
    if (down := await _fault("mp")) is not None:
        return down
    ref = (await request.json())["external_reference"]
    return JSONResponse({"id": f"pref-{ref}", "init_point": f"https://pagamento.invalid/{ref}"}, status_code=201)


@app.put("/checkout/preferences/{_pref}")
async def close_preference(_pref: str) -> JSONResponse:
    return await _fault("mp") or JSONResponse({})


@app.get("/v1/payments/search")
async def search(external_reference: str) -> JSONResponse:
    found = [payments[i] for i in reversed(by_order[external_reference])]
    return await _fault("mp") or JSONResponse({"results": found})


@app.get("/v1/payments/{payment_id}")
async def payment(payment_id: str) -> JSONResponse:
    if (down := await _fault("mp")) is not None:
        return down
    found = payments.get(payment_id)
    return JSONResponse(found) if found else JSONResponse({}, status_code=404)


@app.post("/v1/payments/{payment_id}/refunds")
async def refund(payment_id: str, request: Request) -> JSONResponse:
    if (down := await _fault("mp")) is not None:
        return down
    key = request.headers["x-idempotency-key"]
    if key not in refunds:
        amount = (await request.json()).get("amount") or payments[payment_id]["transaction_amount"]
        refunds[key] = {
            "id": str(next(_ids)), "status": "approved", "payment_id": payment_id, "amount": amount,
            "date_created": datetime.now(timezone.utc).isoformat(),
        }
        payments[payment_id]["status"] = "refunded"
    return JSONResponse(refunds[key], status_code=201)


@app.get("/v1/payments/{payment_id}/refunds")
async def refunds_of(payment_id: str) -> JSONResponse:
    return await _fault("mp") or JSONResponse([r for r in refunds.values() if r["payment_id"] == payment_id])


@app.post("/__pay")
async def pay(request: Request) -> dict[str, str]:
    """O cliente pagou (ou tentou). O aviso sai sozinho, bagunçado como na vida real."""
    data = await request.json()
    payment_id = str(next(_ids))
    payments[payment_id] = {
        "id": payment_id, "status": data["status"], "status_detail": "", "currency_id": "BRL",
        "external_reference": data["order"], "transaction_amount": data["amount"],
        "collector_id": int(SELLER), "live_mode": True, "payment_method_id": "pix",
    }
    by_order[data["order"]].append(payment_id)
    copies = random.choices((1, 2, 5, 20), (80, 12, 6, 2))[0]
    same = str(uuid4())
    for n in range(copies):
        event = same if n % 2 == 0 else str(uuid4())
        task = asyncio.create_task(_notify(payment_id, event, random.expovariate(1.5)))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return {"id": payment_id}


async def _notify(payment_id: str, event: str, wait: float) -> None:
    await asyncio.sleep(wait)
    for pause in (*_RETRIES, None):
        stamp = str(int(time.time()))
        manifest = f"id:{payment_id};request-id:{event};ts:{stamp};"
        seal = hmac.new(HOOK_SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
        try:
            async with app.state.http.post(
                f"{STORE}/api/v1/webhooks/mercadopago?data.id={payment_id}&type=payment",
                json={"action": "payment.updated", "data": {"id": payment_id}, "user_id": SELLER},
                headers={"x-signature": f"ts={stamp},v1={seal}", "x-request-id": event},
            ) as answer:
                stats[f"hook_{answer.status}"] += 1
                # 4xx e recusa consciente (valor errado): insistir uma vez basta
                if answer.status < 400 or (answer.status < 500 and pause != _RETRIES[0]):
                    return
        except (aiohttp.ClientError, TimeoutError):
            stats["hook_no_answer"] += 1
        if pause is not None:
            await asyncio.sleep(pause)
    stats["hook_given_up"] += 1


# --- WhatsApp e IA ---


@app.post("/chat/send/text")
async def send_text(request: Request) -> JSONResponse:
    if (down := await _fault("wa")) is not None:
        return down
    data = await request.json()
    phone, body = str(data["Phone"]), str(data["Body"])
    stats["messages"] += 1
    if code := re.search(r"\*(\d{3} \d{3})\*", body):
        last_code[phone] = code[1]
        return JSONResponse({"code": 200, "data": {"Id": str(uuid4())}})
    if (sector := _SECTORS.get(phone)) is not None:
        # Cada aviso do gestor tem numero proprio: texto igual e repeticao
        mark = hashlib.blake2b(f"{phone}|{body}".encode(), digest_size=12).digest()
        if mark in _seen:
            repeated[f"gestor, {sector}"] += 1
        else:
            found = _REFERENCE.search(body)
            sector_told[sector if found else "low_stock"].append(found[1] if found else body[:40])
        _seen.add(mark)
        return JSONResponse({"code": 200, "data": {"Id": str(uuid4())}})
    order = _ORDER.search(body)
    if order is None:
        replies[phone] += 1
    else:
        if phone == STAFF_PHONE:
            staff_told[order[0]] += 1
            if link := _LINK.search(body):
                links[order[0]] = link[0]
        # O link muda a cada envio: sem ele, texto igual para a mesma pessoa e repeticao
        mark = hashlib.blake2b(f"{phone}|{_LINK.sub('', body)}".encode(), digest_size=12).digest()
        if mark in _seen:
            repeated[order[0]] += 1
        _seen.add(mark)
        if phone == COURIER_PHONE and (PRODUCT_WORD in body or "R$" in body):
            courier_leaks.append(order[0])
    return JSONResponse({"code": 200, "data": {"Id": str(uuid4())}})


@app.api_route("/session/{_path:path}", methods=["GET", "POST"])
async def session(_path: str) -> JSONResponse:
    return await _fault("wa") or JSONResponse({"data": {"Connected": True, "LoggedIn": True}})


@app.post("/llm")
async def llm() -> JSONResponse:
    if (down := await _fault("ai")) is not None:
        return down
    await asyncio.sleep(min(8.0, random.lognormvariate(-0.2, 0.5)))
    return JSONResponse({})


# --- Controle do teste ---


@app.post("/__fault")
async def set_fault(request: Request) -> dict[str, Any]:
    data = await request.json()
    faults[data["name"]].update(down=data.get("down", 0), slow=data.get("slow", 0))
    return faults


@app.get("/__staff")
async def staff() -> dict[str, Any]:
    newest = list(links.items())[-40:]
    return {"links": newest, "code": last_code.get(STAFF_PHONE)}


@app.get("/__summary")
async def summary() -> dict[str, Any]:
    return {
        "payments": [(p["external_reference"], p["id"], p["status"], p["transaction_amount"]) for p in payments.values()],
        "refunds": len(refunds), "refunded": [r["payment_id"] for r in refunds.values()],
        "staff_told": staff_told, "sector_told": sector_told, "repeated": repeated, "replied_phones": len(replies),
        "courier_leaks": courier_leaks, "stats": stats, "hooks_waiting": len(_tasks),
    }


@app.on_event("startup")
async def _open() -> None:
    app.state.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=22))


@app.on_event("shutdown")
async def _close() -> None:
    await app.state.http.close()


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=WORLD_PORT, log_level="warning", access_log=False)
