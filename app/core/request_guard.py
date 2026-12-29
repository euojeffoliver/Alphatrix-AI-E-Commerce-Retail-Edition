"""Protecao de todas as requisicoes: endereco da loja, origem do pedido, limite de tentativas e cabecalhos."""

from __future__ import annotations

import ipaddress
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.services.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LIMITED_WRITES = (
    "/api/v1/auth/login",
    "/api/v1/auth/register",
    "/api/v1/auth/setup-admin",
    "/api/v1/auth/2fa",
    "/api/v1/auth/access-reset",
    "/api/v1/auth/forgot",
    "/api/v1/admin/accounts",
    "/api/v1/admin/staff",
    "/api/v1/admin/website/branding/unlock-2fa",
    "/api/v1/admin/integrations/mercadopago/2fa/unlock",
    "/api/v1/admin/order-refunds/",
    "/api/v1/admin/ai/keys",
    "/api/v1/admin/ai/models",
    "/api/v1/admin/ai/web-search/enable",
    "/api/v1/admin/integrations/whatsapp-cloud",
    "/api/v1/admin/assistant/message",
    "/api/v1/admin/store/settings",
    "/api/v1/admin/website/themes/",
    "/api/v1/cart/items",
    # Impede testar cupons em massa
    "/api/v1/cart/quote",
    "/api/v1/account/",
    "/equipe/pedido/",
    "/equipe/atendimento/",
    "/api/v1/checkout",
    "/api/v1/chat/",
    "/api/v1/deliveries/schedule",
    "/api/v1/admin/documents/upload",
    "/api/v1/admin/rag/query",
    "/api/v1/admin/rag/search",
    "/entrega/",
    "/api/v1/reservations/",
)
# Consultas sem login: as de reserva permitiriam tentar codigos, e as outras duas custam caro ao servidor
_LIMITED_READS = (
    "/api/v1/reservations/",
    "/reservas",
    "/api/v1/deliveries/slots",
    "/api/v1/catalog/hybrid-search",
)
_MB = 1024 * 1024
# O Wuzapi pode mandar a midia do cliente dentro do proprio aviso
_WUZAPI_WEBHOOK, _WUZAPI_MAX_BODY = "/api/v1/webhooks/wuzapi", 32 * _MB
_AUTH_PREFIXES = (
    "/api/v1/auth/login",
    "/api/v1/auth/2fa",
    "/api/v1/auth/access-reset",
    "/api/v1/auth/forgot",
    "/api/v1/account/phone",
    "/equipe/pedido/",
    "/equipe/atendimento/",
    "/api/v1/admin/accounts",
    "/api/v1/admin/staff",
    "/api/v1/admin/website/branding/unlock-2fa",
    "/api/v1/admin/integrations/mercadopago/2fa/unlock",
    "/api/v1/admin/order-refunds/",
    "/api/v1/admin/ai/keys",
    "/api/v1/admin/ai/models",
    "/api/v1/admin/ai/web-search/enable",
    "/api/v1/admin/integrations/whatsapp-cloud",
)
_STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def _netloc(url: str) -> str:
    return (urlparse(url).netloc or "").lower()


def _comes_from_other_site(request: Request) -> bool:
    """Pedido que muda dados e nao nasceu na propria loja (CSRF)."""
    host = (request.headers.get("Host") or "").lower()
    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        origin_host = _netloc(origin)
        return origin.lower() == "null" or bool(origin_host and host and origin_host != host)
    if request.url.path.startswith("/api/v1/webhooks/"):
        return False
    if (request.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
        return True
    referer_host = _netloc((request.headers.get("Referer") or "").strip())
    return bool(referer_host and host and referer_host != host)


class BodyLimit:
    """Para de ler um pedido grande demais, antes que ele ocupe a memoria do servidor.

    Conta o que chega de verdade: o tamanho que o cabecalho promete pode ser mentira ou nem vir.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = max(self.max_bytes, _WUZAPI_MAX_BODY) if scope["path"] == _WUZAPI_WEBHOOK else self.max_bytes
        promised = Headers(scope=scope).get("content-length", "")
        received = int(promised) if promised.isdecimal() and int(promised) > limit else 0

        async def receive_limited() -> Message:
            nonlocal received
            if received <= limit:
                message = await receive()
                received += len(message.get("body", b""))
            if received > limit:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE, "O envio passou do tamanho permitido."
                )
            return message

        await self.app(scope, receive_limited, send)


class RequestGuard:
    """Middleware HTTP da loja. Confere o pedido antes da rota e completa a resposta depois."""

    def __init__(self, settings: Settings, *, limiter: RateLimiter, auth_limiter: RateLimiter) -> None:
        self.settings = settings
        self.limiter = limiter
        self.auth_limiter = auth_limiter
        self.allowed_domain = (settings.app_domain or "").strip().lower()

    async def __call__(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        given_id = (request.headers.get("X-Request-ID") or "").strip()
        request_id = given_id if _SAFE_REQUEST_ID_RE.match(given_id) else str(uuid.uuid4())
        request.state.request_id = request_id
        started = time.perf_counter()

        refusal = self._refusal(request, request_id)
        if refusal is not None:
            return refusal
        response = await call_next(request)
        elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        self._add_headers(request, response, request_id)
        logger.info(
            "%s %s -> %d (%.2fms, request_id=%s)",
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            request_id,
        )
        return response

    def client_ip(self, request: Request) -> str:
        """IP de quem pediu. Os cabecalhos do proxy so valem quando o pedido vem dele."""
        peer = request.client.host if request.client else "unknown"
        if not self.settings.trusted_proxy_headers:
            return peer
        try:
            peer_ip = ipaddress.ip_address(peer)
        except ValueError:
            return peer
        if not (peer_ip.is_private or peer_ip.is_loopback):
            return peer
        real_ip = (request.headers.get("X-Real-IP") or "").strip()
        forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        return (real_ip or forwarded)[:64] or peer

    def _refusal(self, request: Request, request_id: str) -> JSONResponse | None:
        def refuse(
            code: int, name: str, message: str, *, details: dict[str, Any] | None = None, **headers: str
        ) -> JSONResponse:
            return JSONResponse(
                status_code=code,
                headers={**headers, "X-Request-ID": request_id, "X-Content-Type-Options": "nosniff"},
                content={
                    "error": {
                        "code": name,
                        "message": message,
                        "details": details or {},
                        "request_id": request_id,
                    }
                },
            )

        # Em todos os metodos: evita Host Header Injection tambem no OAuth, que usa GET
        hostname = (request.headers.get("Host") or "").lower().split(":", 1)[0]
        if (
            self.settings.app_env == "production"
            and self.allowed_domain
            and hostname
            and hostname != self.allowed_domain
        ):
            return refuse(
                status.HTTP_403_FORBIDDEN, "UNTRUSTED_HOST_HEADER", "Endereço diferente do domínio da loja."
            )
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and _comes_from_other_site(request):
            return refuse(
                status.HTTP_403_FORBIDDEN,
                "CSRF_ORIGIN_MISMATCH",
                "Pedido recusado por segurança. Atualize a página e tente de novo.",
            )
        retry_after = self._seconds_to_wait(request)
        if retry_after is not None:
            return refuse(
                status.HTTP_429_TOO_MANY_REQUESTS,
                "RATE_LIMIT_EXCEEDED",
                "Muitas tentativas seguidas. Aguarde um minuto e tente de novo.",
                details={"retry_after_seconds": retry_after},
                **{"Retry-After": str(retry_after)},
            )
        return None

    def _seconds_to_wait(self, request: Request) -> int | None:
        """Espera pedida a quem passou do limite. Entrada e 2FA tem um limite menor."""
        path = request.url.path
        limited = _LIMITED_READS if request.method in {"GET", "HEAD"} else _LIMITED_WRITES
        group = next((prefix for prefix in limited if path.startswith(prefix)), None)
        if group is None or request.method == "OPTIONS":
            return None
        strict = path.startswith(_AUTH_PREFIXES) and self.settings.app_env != "testing"
        limiter = self.auth_limiter if strict else self.limiter
        allowed, retry_after = limiter.check(f"{self.client_ip(request)}:{group}")
        return None if allowed else retry_after

    @staticmethod
    def _add_headers(request: Request, response: Response, request_id: str) -> None:
        path = request.url.path
        # So a previa de tema abre dentro do painel; nenhum outro site consegue
        own_frame = getattr(request.state, "allow_own_frame", False)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN" if own_frame else "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), geolocation=(), payment=(), microphone=(self)"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        # O Swagger usa scripts inline proprios; a rota que ja definiu uma regra mais estrita fica com a dela
        if not path.startswith(("/docs", "/redoc")) and "Content-Security-Policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                _STRICT_CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'") if own_frame else _STRICT_CSP
            )
        # Evita navegador segurar CSS/JS desatualizado em desenvolvimento
        if path.startswith(("/static/css/", "/static/js/")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
