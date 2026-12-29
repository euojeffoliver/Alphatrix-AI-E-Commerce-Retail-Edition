"""Erros do sistema e como cada um aparece para quem usa."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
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
    except (SQLAlchemyError, OSError, RuntimeError):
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
    """Base dos erros do sistema: codigo HTTP, mensagem para a tela e detalhes."""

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
    """Falta uma configuracao, ou ela esta errada."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="CONFIGURATION_ERROR",
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            details=details,
        )


class DatabaseError(AlphatrixBaseError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="DATABASE_ERROR",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            details=details,
        )


class StoreBusyError(AlphatrixBaseError):
    """O pedido esperou demais a vez dele no banco."""

    def __init__(self) -> None:
        super().__init__(
            "Muita gente na loja agora. Espere alguns segundos e tente de novo.",
            code="STORE_BUSY",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )


class ResourceNotFoundError(AlphatrixBaseError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="RESOURCE_NOT_FOUND",
            status_code=status.HTTP_404_NOT_FOUND,
            details=details,
        )


class DomainValidationError(AlphatrixBaseError):
    """Uma regra da loja nao deixou."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            code="VALIDATION_ERROR",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            details=details,
        )


class AuthenticationError(AlphatrixBaseError):
    def __init__(self, message: str = "Entre na sua conta para continuar.") -> None:
        super().__init__(
            message,
            code="AUTHENTICATION_ERROR",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class AuthorizationError(AlphatrixBaseError):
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
    """Um servico de fora falhou: IA, WhatsApp ou Mercado Pago."""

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
    "phone": "WhatsApp com DDD",
    "new_password": "Senha nova",
    "code": "Código",
    "setup_code": "Código de instalação",
    "sku": "SKU",
    "name": "Nome",
    "price": "Preço",
    "description": "Descrição",
    "quantity": "Quantidade",
    "max_open": "Pedidos abertos por cliente",
    "quantity_available": "Estoque disponível",
    "stock_change": "Mudança no estoque",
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
    elif err_type == "greater_than":
        human_msg = f"Precisa ser maior que {ctx.get('gt', 0)}."
    elif err_type == "less_than_equal":
        human_msg = f"O valor máximo permitido é {ctx.get('le')}."
    elif err_type in {"int_from_float", "int_parsing", "int_type"}:
        human_msg = "Informe um número inteiro."
    elif err_type in {"int_parsing_size", "decimal_max_digits", "decimal_whole_digits"}:
        human_msg = "Número grande demais."
    elif err_type == "decimal_max_places":
        human_msg = f"Use no máximo {ctx.get('decimal_places', 2)} casas depois da vírgula."
    elif err_type in {"decimal_parsing", "decimal_type", "float_parsing", "finite_number"}:
        human_msg = "Informe um número válido."
    elif err_type in {"bool_parsing", "bool_type"}:
        human_msg = "Informe sim ou não."
    elif err_type.startswith(("date", "time")):
        human_msg = "Data ou horário inválido."
    elif err_type == "string_type":
        human_msg = "Informe um texto."
    elif err_type == "string_pattern_mismatch":
        human_msg = "Formato inválido."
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


class _ErrorJSON(JSONResponse):
    """O erro pode repetir o que a pessoa digitou, inclusive um caractere quebrado, que vira "?"."""

    def render(self, content: Any) -> bytes:
        return json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")


def _error_response(
    request: Request,
    status_code: int,
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse | HTMLResponse:
    """Quem abriu uma pagina recebe uma pagina; quem chamou a API recebe JSON."""
    if _wants_html_error(request):
        return _render_error_page(request, status_code)
    return _ErrorJSON(
        status_code=status_code,
        content=_build_error_payload(
            code=code,
            message=message,
            request_id=getattr(request.state, "request_id", None),
            details=details,
        ),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Todo erro da API sai no mesmo formato, sem mostrar detalhe interno.

    Regra da loja, dado invalido, recusa do banco e erro inesperado: cada um tem a sua
    mensagem, e o motivo tecnico fica so no log.
    """

    @app.exception_handler(AlphatrixBaseError)
    async def handle_store_rule(request: Request, exc: AlphatrixBaseError) -> JSONResponse | HTMLResponse:
        logger.warning(
            "Domain error [%s] on %s %s: %s", exc.code, request.method, request.url.path, exc.message
        )
        return _error_response(
            request, exc.status_code, code=exc.code, message=exc.message, details=exc.details
        )

    @app.exception_handler(RequestValidationError)
    async def handle_invalid_data(request: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [_format_pydantic_error_pt(err) for err in exc.errors()]
        reasons = [f"{e['field']}: {e['msg']}" if e.get("field") else e["msg"] for e in errors]
        message = (
            "Não foi possível validar os dados — " + " | ".join(reasons)
            if reasons
            else "Não foi possível validar os dados enviados."
        )
        logger.info("Request validation failed on %s %s: %s", request.method, request.url.path, message)
        return _ErrorJSON(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=_build_error_payload(
                code="REQUEST_VALIDATION_ERROR",
                message=message,
                request_id=getattr(request.state, "request_id", None),
                details={"errors": errors},
            ),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse | HTMLResponse:
        return _error_response(
            request, exc.status_code, code=f"HTTP_{exc.status_code}", message=str(exc.detail)
        )

    async def refuse_by_database(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
        """O banco barrou o dado: numero maior que o campo, ou dois cliques gravando a mesma coisa."""
        logger.error(
            "Database refused %s %s: %s", request.method, request.url.path, type(exc).__name__, exc_info=exc
        )
        if isinstance(exc, IntegrityError):
            return _error_response(
                request,
                status.HTTP_409_CONFLICT,
                code="ALREADY_SAVED",
                message="Isso já foi salvo ou mudou agora há pouco. Atualize a página e confira.",
            )
        return _error_response(
            request,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            code="NUMBER_TOO_LARGE",
            message="Número grande demais. Confira o que foi digitado.",
        )

    for refused in (OverflowError, DataError, IntegrityError):
        app.add_exception_handler(refused, refuse_by_database)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse | HTMLResponse:
        logger.exception(
            "Unhandled error on %s %s (request_id=%s)",
            request.method,
            request.url.path,
            getattr(request.state, "request_id", None),
        )
        return _error_response(
            request,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="INTERNAL_SERVER_ERROR",
            message="Algo deu errado aqui dentro. Tente de novo em alguns instantes.",
        )
