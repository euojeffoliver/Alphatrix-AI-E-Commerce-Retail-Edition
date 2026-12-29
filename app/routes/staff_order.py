"""Pedido para a equipe de vendas, fora do painel: abre com codigo no WhatsApp e so muda o andamento.

Cancelar e estornar continuam apenas no painel. Abrir a pagina nunca muda nada: o WhatsApp abre o link
sozinho para montar a previa.
"""

from __future__ import annotations

from fastapi import APIRouter, Cookie, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import NotificationRecipient, Order
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.deps import audit_context, get_app_settings
from app.routes.web import render_no_cache
from app.services import staff_order_link as links
from app.services.account_access import CodeLimitError, mask_phone
from app.services.courier_delivery import STEPS_WITH_COURIER, choose_courier, describe_courier
from app.services.order_admin_service import (
    STATUS_LABELS,
    change_order_status,
    check_pickup,
    display_status,
    get_order,
    next_statuses,
    serialize_admin_order,
    step_tells_customer,
)
from app.services.order_messages import money
from app.services.store_config_service import get_store_settings_snapshot

router = APIRouter(prefix="/equipe/pedido", include_in_schema=False)

DEVICE_COOKIE = "alphatrix_staff_device"
# O endereco leva so a chave do aviso: texto vindo do link nunca aparece na pagina
CODE_NOTICES = {
    "enviado": ("info", "Enviamos um código para o seu WhatsApp. Ele vale por 10 minutos."),
    "falhou": ("error", "O código não saiu. Tente de novo em 1 minuto ou avise quem cuida da loja."),
    "espere": ("error", "Você pediu códigos demais. Aguarde um pouco: são 60 segundos entre um e outro e 3 por hora."),
    "errado": ("error", "Código errado ou vencido. Confira ou peça outro."),
}
_NOTICES = {
    **CODE_NOTICES,
    "atualizado": ("success", "Situação atualizada."),
    "entregador": ("error", "Escolha o entregador para continuar."),
    "mudou": ("error", "A situação deste pedido já tinha mudado. Confira abaixo como ele está agora."),
}


def _open(
    db: Session, settings: Settings, order_number: str, token: str
) -> tuple[Order, NotificationRecipient] | None:
    """None para link vencido, falso ou de alguem pausado: a pagina responde igual nos tres casos."""
    clean = order_number.strip().upper()
    person = links.link_owner(db, settings, clean, token)
    if person is None:
        return None
    try:
        return get_order(db, clean), person
    except ResourceNotFoundError:
        return None


def staff_page(
    request: Request, db: Session, settings: Settings, *, name: str, code: int = 200, **context: object
) -> HTMLResponse:
    """Pagina aberta pelo link da equipe."""
    response = render_no_cache(
        request=request,
        name=name,
        context={"store_cfg": get_store_settings_snapshot(db, settings=settings), **context},
    )
    response.status_code = code
    # O endereco tem a assinatura: nao pode vazar para outros sites nem para buscadores
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _page(request: Request, db: Session, settings: Settings, *, code: int = 200, **context: object) -> HTMLResponse:
    return staff_page(request, db, settings, name="store/staff_order.html", code=code, **context)


def _back(order: Order, token: str, notice: str) -> RedirectResponse:
    return RedirectResponse(
        f"/equipe/pedido/{order.order_number}/{token}?aviso={notice}", status_code=status.HTTP_303_SEE_OTHER
    )


def _steps(order: Order) -> list[str]:
    return [step for step in next_statuses(order) if step != "cancelled"]


def _is_closed(order: Order) -> bool:
    return display_status(order) in {"delivered", "cancelled"} or order.payment_status == "refunded"


@router.get("/{order_number}/{token}", response_class=HTMLResponse)
def staff_order_page(
    order_number: str,
    token: str,
    request: Request,
    aviso: str = "",
    confirmar: str = "",
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    opened = _open(db, settings, order_number, token)
    if opened is None:
        return _page(request, db, settings, view="invalid", code=404)
    order, person = opened
    base = {
        "number": order.order_number,
        "url": f"/equipe/pedido/{order.order_number}/{token}",
        "notice": _NOTICES.get(aviso),
        "status_label": STATUS_LABELS[display_status(order)],
    }
    if _is_closed(order):
        return _page(request, db, settings, view="closed", refunded=order.payment_status == "refunded", **base)
    if not links.device_is_cleared(db, settings, person, device):
        return _page(
            request, db, settings, view="code", person=person.recipient_name,
            phone=mask_phone(person.whatsapp_phone), code_sent=aviso in {"enviado", "errado", "espere"},
            what="o pedido", **base,
        )
    steps = _steps(order)
    if confirmar in steps:
        return _page(request, db, settings, view="confirm", step=confirmar, step_label=STATUS_LABELS[confirmar],
                     customer_told=step_tells_customer(db, confirmar),
                     courier=describe_courier(db, order) if confirmar in STEPS_WITH_COURIER else None, **base)
    data = serialize_admin_order(db, order, detail=True)
    return _page(
        request, db, settings, view="order", order=data, money=money, person=person.recipient_name,
        steps=[(step, STATUS_LABELS[step]) for step in steps],
        courier=data["courier"],
        pickup=check_pickup(db, order.order_number) if data["is_pickup"] else None, **base,
    )


@router.post("/{order_number}/{token}/codigo")
def staff_order_send_code(
    order_number: str,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, order_number, token)
    if opened is None:
        return _page(request, db, settings, view="invalid", code=404)
    order, person = opened
    if _is_closed(order):
        return _back(order, token, "")
    try:
        sent = links.send_access_code(
            db, settings, person, transport=getattr(request.app.state, "wuzapi_http_transport", None)
        )
    except CodeLimitError:
        return _back(order, token, "espere")
    return _back(order, token, "enviado" if sent else "falhou")


@router.post("/{order_number}/{token}/entrar")
def staff_order_enter(
    order_number: str,
    token: str,
    request: Request,
    code: str = Form(default="", max_length=12),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, order_number, token)
    if opened is None:
        return _page(request, db, settings, view="invalid", code=404)
    order, person = opened
    if not links.confirm_access_code(
        db, settings, person, code=code, entity=("order", order.order_number), audit=audit_context(request)
    ):
        return _back(order, token, "errado")
    response = _back(order, token, "")
    response.set_cookie(
        key=DEVICE_COOKIE,
        value=links.device_token(settings, person),
        max_age=int(links.DEVICE_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=settings.app_env == "production",
        path="/equipe",
    )
    return response


@router.post("/{order_number}/{token}/situacao")
def staff_order_change(
    order_number: str,
    token: str,
    request: Request,
    step: str = Form(default="", max_length=32),
    courier_id: int | None = Form(default=None, ge=1),
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, order_number, token)
    if opened is None:
        return _page(request, db, settings, view="invalid", code=404)
    order, person = opened
    if not links.device_is_cleared(db, settings, person, device):
        return _back(order, token, "")
    if _is_closed(order) or step not in _steps(order):
        return _back(order, token, "mudou")
    courier = describe_courier(db, order) if step in STEPS_WITH_COURIER else None
    # Com um entregador so, ele e escolhido sozinho
    if courier and courier["choose_with_step"] and courier_id is None:
        if len(courier["options"]) > 1 or courier["everyone_declined"]:
            return _back(order, token, "entregador")
    try:
        change_order_status(
            db,
            settings,
            order=order,
            target=step,
            actor=None,
            actor_channel=links.CHANNEL,
            actor_identifier=links.describe(person),
            notify=True,
            forward_only=True,
            courier_id=courier_id,
            audit=audit_context(request),
            wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
            mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
        )
    except DomainValidationError:
        # Outra pessoa mudou o pedido no mesmo instante
        db.rollback()
        return _back(order, token, "mudou")
    return _back(order, token, "atualizado")


@router.post("/{order_number}/{token}/entregador")
def staff_order_courier(
    order_number: str,
    token: str,
    request: Request,
    courier_id: int = Form(ge=1),
    replaces: int | None = Form(default=None, ge=1),
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, order_number, token)
    if opened is None:
        return _page(request, db, settings, view="invalid", code=404)
    order, person = opened
    if not links.device_is_cleared(db, settings, person, device):
        return _back(order, token, "")
    try:
        choose_courier(
            db,
            settings,
            order=order,
            courier_id=courier_id,
            replaces=replaces,
            actor=None,
            actor_channel=links.CHANNEL,
            actor_identifier=links.describe(person),
            wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
            **audit_context(request),
        )
    except DomainValidationError:
        db.rollback()
        return _back(order, token, "mudou")
    return _back(order, token, "atualizado")
