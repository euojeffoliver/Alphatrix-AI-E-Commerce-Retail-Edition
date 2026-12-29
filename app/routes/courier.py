"""Link do entregador: ver a entrega, confirmar a saida ou a chegada e avisar que nao pode ir, sem login.

Cada um tem o seu. Se a loja passou a entrega para outra pessoa, o link antigo nao mostra nem muda nada.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.models import NotificationRecipient, Order
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.routes.deps import audit_context, get_app_settings
from app.routes.web import render_no_cache
from app.services.courier_delivery import CHANNEL, READY, decline, holder, link_owner
from app.services.order_admin_service import ARRIVED, change_order_status, display_status, get_order, step_tells_customer
from app.services.order_messages import buyer_contact, is_pickup_order
from app.services.staff_order_link import describe
from app.services.store_config_service import get_store_settings_snapshot

router = APIRouter(prefix="/entrega", include_in_schema=False)


def _delivery_order(
    db: Session, settings: Settings, order_number: str, token: str
) -> tuple[Order, NotificationRecipient]:
    """Mesma resposta para numero ou assinatura errados: o link nao serve para descobrir pedidos."""
    clean = order_number.strip().upper()
    person = link_owner(db, settings, clean, token)
    if person is None:
        raise ResourceNotFoundError("Entrega não encontrada.")
    order = get_order(db, clean)
    if is_pickup_order(order):
        raise ResourceNotFoundError("Entrega não encontrada.")
    return order, person


def _is_theirs(db: Session, order: Order, person: NotificationRecipient) -> bool:
    current = holder(db, order)
    return current is not None and current.id == person.id


@router.get("/{order_number}/{token}", response_class=HTMLResponse)
def courier_page(
    order_number: str,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    order, person = _delivery_order(db, settings, order_number, token)
    name, phone = buyer_contact(db, order)
    response = render_no_cache(
        request=request,
        name="store/courier.html",
        context={
            "order": order,
            "theirs": _is_theirs(db, order, person),
            "state": display_status(order),
            "recipient": order.recipient_name or name,
            "phone": order.recipient_phone or phone,
            "customer_told": step_tells_customer(db, "delivered"),
            "action_url": f"/entrega/{order.order_number}/{token}",
            "store_cfg": get_store_settings_snapshot(db, settings=settings),
        },
    )
    # O endereco tem a assinatura: nao pode vazar para outros sites nem para buscadores
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


# Antes da rota de etapas, que so aceita "saida" e "entregue"
@router.post("/{order_number}/{token}/nao-posso")
def courier_declines(
    order_number: str,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> RedirectResponse:
    order, person = _delivery_order(db, settings, order_number, token)
    decline(
        db,
        settings,
        order=order,
        person=person,
        audit=audit_context(request),
        wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
    )
    return RedirectResponse(f"/entrega/{order.order_number}/{token}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/{order_number}/{token}/{step}")
def courier_confirm(
    order_number: str,
    token: str,
    step: Literal["saida", "entregue"],
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> RedirectResponse:
    order, person = _delivery_order(db, settings, order_number, token)
    # A troca no painel usa a mesma trava: quem perdeu a entrega nao confirma no mesmo instante
    db.refresh(order, with_for_update=True)
    target = "shipped" if step == "saida" else "delivered"
    before_leaving = {"confirmed", ARRIVED, "preparing", READY}
    allowed = {"shipped": before_leaving, "delivered": before_leaving | {"shipped"}}
    # Toque repetido ou pedido ja encerrado so recarrega a pagina com a situacao atual
    if _is_theirs(db, order, person) and display_status(order) in allowed[target] and order.payment_status not in {"pending", "failed", "refunded"}:
        try:
            change_order_status(
                db,
                settings,
                order=order,
                target=target,
                actor=None,
                actor_channel=CHANNEL,
                actor_identifier=describe(person),
                notify=True,
                forward_only=True,
                audit=audit_context(request),
                wuzapi_transport=getattr(request.app.state, "wuzapi_http_transport", None),
                mp_transport=getattr(request.app.state, "mercadopago_http_transport", None),
            )
        except DomainValidationError:
            # A loja mudou o pedido no mesmo instante: a pagina mostra como ele ficou
            db.rollback()
    return RedirectResponse(
        f"/entrega/{order.order_number}/{token}", status_code=status.HTTP_303_SEE_OTHER
    )
