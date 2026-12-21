"""Excecoes de dominio e handlers padronizados de resposta JSON."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)
_TEMPLATES_DIR = Path(__file__).resolve().parent / "frontend" / "templates"
_error_templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

_NON_HTML_PREFIXES = ("/api/", "/static/", "/media/", "/docs", "/redoc", "/openapi.json", "/health", "/metrics")


def _wants_html_error(request: Request) -> bool:
    path = request.url.path or "/"
    if any(path == p or path.startswith(p) for p in _NON_HTML_PREFIXES):
        return False
    if request.method not in {"GET", "HEAD"}:
        return False
    accept = (request.headers.get("accept") or "").lower()
    return "text/html" in accept


def _error_notice_copy(status_code: int) -> tuple[str, str, bool]:
    """Retorna (titulo, mensagem, mostrar_login) sem expor codigos de erro HTTP."""
    if status_code == status.HTTP_401_UNAUTHORIZED:
        return (
            "Autenticação necessária",
            "Para continuar acessando esta área, entre na sua conta ou volte para a página inicial da loja.",
            True,
        )
    if status_code == status.HTTP_403_FORBIDDEN:
        return (
            "Acesso não permitido",
            "Você não possui permissão para visualizar ou acessar este endereço no momento.",
            True,
        )
    if status_code == status.HTTP_404_NOT_FOUND:
        return (
            "Página não encontrada",
            "O endereço que você tentou acessar não está disponível ou pode ter sido movido.",
            False,
        )
    if status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
        return (
            "Ação indisponível",
            "Não foi possível processar esta solicitação por este endereço. Volte para a loja e tente novamente.",
            False,
        )
    if status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        return (
            "Muitas tentativas",
            "Recebemos muitas solicitações em sequência. Aguarde alguns instantes antes de tentar novamente.",
            False,
        )
    return (
        "Não foi possível carregar esta página",
        "Ocorreu uma instabilidade temporária ao processar seu acesso. Tente novamente em instantes.",
        False,
    )


def _render_error_page(request: Request, status_code: int) -> HTMLResponse:
    title, message, show_login = _error_notice_copy(status_code)
    store_cfg: dict[str, Any] = {
        "store_name": "ALPHATRIX",
        "tagline": "Curadoria & Inovação",
        "theme_tokens": {},
    }
    try:
        db_manager = getattr(request.app.state, "db_manager", None)
        if db_manager is not None:
            from app.services.store_config_service import get_store_settings_snapshot

            with db_manager.session_factory() as db:
                store_cfg = get_store_settings_snapshot(db)
    except Exception:
        pass

    response = _error_templates.TemplateResponse(
        request=request,
        name="error.html",
        context={
            "store_cfg": store_cfg,
            "current_user": None,
            "cart_count": 0,
            "notice_title": title,
            "notice_message": message,
            "show_login": show_login,
        },
        status_code=status_code,
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


class AlphatrixBaseError(Exception):
    """Base structured exception for the ALPHATRIX AI Commerce platform."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "INTERNAL_ERROR",
        status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class ConfigurationError(AlphatrixBaseError):
    """Raised when required application configuration is invalid or missing."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="CONFIGURATION_ERROR",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            details=details,
        )


class DatabaseError(AlphatrixBaseError):
    """Raised when an operational database operation fails."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="DATABASE_ERROR",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=details,
        )


class ResourceNotFoundError(AlphatrixBaseError):
    """Raised when a requested domain entity cannot be found."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="RESOURCE_NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
            details=details,
        )


class DomainValidationError(AlphatrixBaseError):
    """Raised when a business rule or input validation check fails."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="VALIDATION_ERROR",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


class AuthenticationError(AlphatrixBaseError):
    """Raised when user or admin authentication fails."""

    def __init__(self, message: str = "Authentication required") -> None:
        super().__init__(
            message,
            code="AUTHENTICATION_ERROR",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class AuthorizationError(AlphatrixBaseError):
    """Raised when an authenticated actor lacks permissions for an action."""

    def __init__(
        self,
        message: str = "Insufficient permissions",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            code="AUTHORIZATION_ERROR",
            status_code=status.HTTP_403_FORBIDDEN,
            details=details,
        )


class ExternalServiceError(AlphatrixBaseError):
    """Raised when an external AI provider or service fails."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="EXTERNAL_SERVICE_ERROR",
            status_code=status.HTTP_502_BAD_GATEWAY,
            details=details,
        )


_VALIDATION_FIELD_LABELS: dict[str, str] = {
    "customer_name": "Nome completo",
    "customer_phone": "Telefone / WhatsApp com DDD",
    "shipping_address": "Endereço de entrega",
    "payment_method": "Forma de pagamento",
    "fulfillment_mode": "Modalidade de retirada/entrega",
    "notes": "Observações",
    "email": "E-mail",
    "password": "Senha",
    "full_name": "Nome completo",
    "message": "Mensagem",
    "code": "Código 2FA",
    "sku": "SKU",
    "name": "Nome",
    "price": "Preço",
    "description": "Descrição",
    "quantity": "Quantidade",
    "quantity_available": "Estoque disponível",
}


def _format_pydantic_error_pt(err: dict[str, Any]) -> dict[str, Any]:
    """Traduz e explica erros do Pydantic com o campo afetado em linguagem clara."""
    loc = [part for part in err.get("loc", ()) if part not in ("body", "query", "path")]
    raw_field = str(loc[-1]) if loc else ""
    field_label = _VALIDATION_FIELD_LABELS.get(raw_field, raw_field.replace("_", " ").strip() or "Dados enviados")

    err_type = str(err.get("type", "value_error"))
    raw_msg = str(err.get("msg", "Valor inválido"))
    ctx = err.get("ctx") if isinstance(err.get("ctx"), dict) else {}

    if raw_msg.startswith("Value error, "):
        human_msg = raw_msg.removeprefix("Value error, ").strip()
    elif err_type == "missing" or raw_msg == "Field required":
        human_msg = "Campo obrigatório não informado."
    elif err_type == "string_too_short":
        min_len = ctx.get("min_length", "")
        human_msg = f"Precisa ter pelo menos {min_len} caracteres." if min_len else "Texto muito curto."
    elif err_type == "string_too_long":
        max_len = ctx.get("max_length", "")
        human_msg = f"Limite máximo de {max_len} caracteres excedido." if max_len else "Texto muito longo."
    elif err_type == "greater_than_equal":
        human_msg = f"O valor mínimo permitido é {ctx.get('ge', 0)}."
    elif err_type in {"literal_error", "enum"}:
        human_msg = "Opção selecionada não é válida."
    elif err_type in {"json_invalid", "model_type"}:
        human_msg = "Formato JSON inválido na requisição."
    else:
        human_msg = raw_msg

    return {
        "loc": list(err.get("loc", ())),
        "field": field_label,
        "msg": human_msg,
        "type": err_type,
    }


def _build_error_payload(
    *,
    code: str,
    message: str,
    request_id: str | None = None,
    details: dict[str, Any] | list[Any] | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details if details is not None else {},
            "request_id": request_id,
        }
    }


def register_exception_handlers(app: FastAPI) -> None:
    """Attach standardized JSON exception handlers to the FastAPI application."""

    @app.exception_handler(AlphatrixBaseError)
    async def handle_alphatrix_error(request: Request, exc: AlphatrixBaseError) -> JSONResponse | HTMLResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.warning(
            "Domain error [%s] on %s %s: %s",
            exc.code,
            request.method,
            request.url.path,
            exc.message,
        )
        if _wants_html_error(request):
            return _render_error_page(request, exc.status_code)
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_payload(
                code=exc.code,
                message=exc.message,
                request_id=request_id,
                details=exc.details,
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        sanitized_errors = [_format_pydantic_error_pt(err) for err in exc.errors()]
        summary_parts = [
            f"{item['field']}: {item['msg']}" if item.get("field") else item["msg"]
            for item in sanitized_errors
        ]
        detailed_msg = (
            "Não foi possível validar os dados — " + " | ".join(summary_parts)
            if summary_parts
            else "Não foi possível validar os dados enviados."
        )
        logger.info("Request validation failed on %s %s: %s", request.method, request.url.path, detailed_msg)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_build_error_payload(
                code="REQUEST_VALIDATION_ERROR",
                message=detailed_msg,
                request_id=request_id,
                details={"errors": sanitized_errors},
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse | HTMLResponse:
        if _wants_html_error(request):
            return _render_error_page(request, exc.status_code)
        request_id = getattr(request.state, "request_id", None)
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_error_payload(
                code=f"HTTP_{exc.status_code}",
                message=str(exc.detail),
                request_id=request_id,
            ),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
        request_id = getattr(request.state, "request_id", None)
        logger.exception(
            "Unhandled error on %s %s (request_id=%s)",
            request.method,
            request.url.path,
            request_id,
        )
        if _wants_html_error(request):
            return _render_error_page(request, status.HTTP_500_INTERNAL_SERVER_ERROR)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=_build_error_payload(
                code="INTERNAL_SERVER_ERROR",
                message="An unexpected internal error occurred",
                request_id=request_id,
            ),
        )
