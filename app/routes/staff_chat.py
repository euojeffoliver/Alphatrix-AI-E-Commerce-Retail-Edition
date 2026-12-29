"""Atendimento humano para o colaborador, fora do painel: abre com codigo no WhatsApp e responde o cliente.

Abrir a pagina nunca assume nem envia nada: o WhatsApp abre o link sozinho para montar a previa.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Cookie, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.agents.chat_service import ChatService
from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import HumanHandoff, NotificationRecipient
from app.database.session import get_db
from app.exceptions import DomainValidationError
from app.routes.chat import get_chat_service
from app.routes.deps import audit_context, channel_transports, get_app_settings
from app.routes.staff_order import CODE_NOTICES, staff_page
from app.services import handoff_desk as desk
from app.services import staff_order_link as links
from app.services.account_access import CodeLimitError, mask_phone

router = APIRouter(prefix="/equipe/atendimento", include_in_schema=False)

# Separado do cookie dos pedidos: a mesma pessoa pode estar nos dois setores
DEVICE_COOKIE = "alphatrix_staff_chat"
_TEMPLATE = "store/staff_chat.html"
_NOTICES = {
    **CODE_NOTICES,
    "tarde": ("error", "Outra pessoa assumiu este atendimento antes."),
    "tentando": ("info", "O WhatsApp não aceitou agora. A mensagem está guardada e vamos tentar de novo."),
    "duvida": ("error", "Sem confirmação do WhatsApp. Confira no celular da loja antes de escrever de novo."),
    "recusada": ("error", "A mensagem não saiu. Confira o texto e tente de novo."),
}
_OUTCOMES = {"retry": "tentando", "doubt": "duvida"}


def _open(
    db: Session, settings: Settings, handoff_id: int, token: str
) -> tuple[HumanHandoff, NotificationRecipient] | None:
    """None para link vencido, falso ou de alguem pausado: a pagina responde igual nos tres casos."""
    person = desk.link_owner(db, settings, handoff_id, token)
    handoff = db.get(HumanHandoff, handoff_id) if person is not None else None
    return (handoff, person) if handoff is not None and person is not None else None


def _back(handoff: HumanHandoff, token: str, notice: str = "") -> RedirectResponse:
    query = f"?aviso={notice}" if notice else ""
    return RedirectResponse(
        f"/equipe/atendimento/{handoff.id}/{token}{query}", status_code=status.HTTP_303_SEE_OTHER
    )


def _audit(db: Session, request: Request, action: str, handoff: HumanHandoff, person: NotificationRecipient) -> None:
    record_audit_log(
        db,
        action=action,
        entity_type="human_handoff",
        entity_id=str(handoff.id),
        actor_channel=links.CHANNEL,
        actor_identifier=links.describe(person),
        **audit_context(request),
    )
    db.commit()


def _is_mine(
    db: Session, settings: Settings, handoff: HumanHandoff, person: NotificationRecipient, device: str | None
) -> bool:
    """Celular liberado e atendimento assumido por esta pessoa."""
    owner = desk.holder(db, handoff)
    return owner is not None and owner.id == person.id and links.device_is_cleared(db, settings, person, device)


@router.get("/{handoff_id}/{token}", response_class=HTMLResponse)
def staff_chat_page(
    handoff_id: int,
    token: str,
    request: Request,
    aviso: str = "",
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> HTMLResponse:
    def page(view: str, code: int = 200, **context: Any) -> HTMLResponse:
        return staff_page(request, db, settings, name=_TEMPLATE, code=code, view=view, **context)

    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return page("invalid", code=404)
    handoff, person = opened
    base = {"number": handoff.id, "url": request.url.path, "notice": _NOTICES.get(aviso), "person": person.recipient_name}
    if not links.device_is_cleared(db, settings, person, device):
        return page(
            "code",
            phone=mask_phone(person.whatsapp_phone),
            code_sent=aviso in {"enviado", "errado", "espere"},
            what="o atendimento",
            **base,
        )
    base["others"] = [
        (other.id, desk.customer_name(db, other), desk.page_url(settings, person, other.id))
        for other in desk.others_open(db, person, handoff.id)
    ]
    if handoff.status == "resolved":
        return page("closed", **base)
    owner = desk.holder(db, handoff)
    if owner is not None and owner.id != person.id:
        return page("taken", owner=owner.recipient_name, **base)
    base |= {
        "customer": desk.customer_name(db, handoff),
        "reason": desk.clean_summary(handoff.reason),
        "summary": handoff.summary,
    }
    if owner is None:
        return page("offer", **base)
    desk.mark_seen(db, handoff)
    return page(
        "chat", messages=desk.talk(db, handoff), blocked=desk.why_not_reply(db, handoff), max_reply=desk.MAX_REPLY,
        on_site=desk.is_on_site(handoff), **base
    )


@router.get("/{handoff_id}/{token}/mensagens")
def staff_chat_messages(
    handoff_id: int,
    token: str,
    depois: int = 0,
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    """A tela aberta busca aqui o que chegou. 403 manda recarregar: o acesso ou o atendimento mudou."""
    opened = _open(db, settings, handoff_id, token)
    if opened is None or not _is_mine(db, settings, *opened, device) or opened[0].status == "resolved":
        return JSONResponse({"messages": []}, status_code=status.HTTP_403_FORBIDDEN)
    desk.mark_seen(db, opened[0])
    return JSONResponse({"messages": desk.talk(db, opened[0], after=max(0, depois))}, headers={"Cache-Control": "no-store"})


@router.post("/{handoff_id}/{token}/codigo")
def staff_chat_send_code(
    handoff_id: int,
    token: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return staff_page(request, db, settings, name=_TEMPLATE, code=404, view="invalid")
    handoff, person = opened
    try:
        sent = links.send_access_code(
            db, settings, person, transport=getattr(request.app.state, "wuzapi_http_transport", None)
        )
    except CodeLimitError:
        return _back(handoff, token, "espere")
    return _back(handoff, token, "enviado" if sent else "falhou")


@router.post("/{handoff_id}/{token}/entrar")
def staff_chat_enter(
    handoff_id: int,
    token: str,
    request: Request,
    code: str = Form(default="", max_length=12),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return staff_page(request, db, settings, name=_TEMPLATE, code=404, view="invalid")
    handoff, person = opened
    if not links.confirm_access_code(
        db, settings, person, code=code, entity=("human_handoff", str(handoff.id)), audit=audit_context(request)
    ):
        return _back(handoff, token, "errado")
    response = _back(handoff, token)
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


@router.post("/{handoff_id}/{token}/assumir")
def staff_chat_take(
    handoff_id: int,
    token: str,
    request: Request,
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return staff_page(request, db, settings, name=_TEMPLATE, code=404, view="invalid")
    handoff, person = opened
    if not links.device_is_cleared(db, settings, person, device):
        return _back(handoff, token)
    if not desk.take(db, handoff, person):
        return _back(handoff, token, "tarde")
    _audit(db, request, "handoff.taken", handoff, person)
    return _back(handoff, token)


@router.post("/{handoff_id}/{token}/responder")
def staff_chat_reply(
    handoff_id: int,
    token: str,
    request: Request,
    text: str = Form(default="", max_length=4000),
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    chat_service: ChatService = Depends(get_chat_service),
) -> Response:
    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return staff_page(request, db, settings, name=_TEMPLATE, code=404, view="invalid")
    handoff, person = opened
    if not _is_mine(db, settings, handoff, person, device):
        return _back(handoff, token)
    try:
        outcome = chat_service.reply_as_team(
            db, handoff, text=text, by=person.recipient_name, **channel_transports(request)
        )
    except DomainValidationError:
        db.rollback()
        return _back(handoff, token, "recusada")
    return _back(handoff, token, _OUTCOMES.get(outcome, ""))


@router.post("/{handoff_id}/{token}/encerrar")
def staff_chat_finish(
    handoff_id: int,
    token: str,
    request: Request,
    device: str | None = Cookie(default=None, alias=DEVICE_COOKIE),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> Response:
    opened = _open(db, settings, handoff_id, token)
    if opened is None:
        return staff_page(request, db, settings, name=_TEMPLATE, code=404, view="invalid")
    handoff, person = opened
    if _is_mine(db, settings, handoff, person, device) and handoff.status != "resolved":
        desk.finish(db, handoff, notes=f"Encerrado por {person.recipient_name}.")
        _audit(db, request, "handoff.finished", handoff, person)
    return _back(handoff, token)
