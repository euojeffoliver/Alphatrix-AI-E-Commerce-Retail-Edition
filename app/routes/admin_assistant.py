"""Rotas do assistente do painel (produtos e campanhas). So administrador, com 2FA."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.admin_assistant import run_admin_assistant
from app.config import Settings
from app.core.audit import record_audit_log
from app.database.models import Campaign, User
from app.database.session import get_db
from app.exceptions import DomainValidationError, ResourceNotFoundError
from app.multimodal.capabilities import validate_image_upload
from app.routes.deps import audit_context, get_app_settings, require_admin, require_fresh_second_factor
from app.services import site_campaign_service as site
from app.services.campaign_coupon_service import campaign_results, sync_issued_coupons
from app.services.operations_service import prepare_campaign_logic
from app.services.store_config_service import invalidate_store_settings_cache
from app.services.upload_security import read_upload_bounded
from app.services.whatsapp_cloud_service import build_whatsapp_sender, can_start_conversation

router = APIRouter(prefix="/api/v1/admin/assistant", tags=["Admin Assistant"])
SOURCE = "admin_assistant"


class HistoryItem(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(..., max_length=4000)


class Draft(BaseModel):
    """Cartao que esta na tela, com o que o administrador ja digitou nele."""

    type: Literal["new_product", "product_change", "product_action", "campaign"]
    product_id: int | None = None
    action: str | None = Field(default=None, max_length=16)
    sku: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    category: str | None = Field(default=None, max_length=120)
    price: str | None = Field(default=None, max_length=20)
    quantity: str | None = Field(default=None, max_length=12)
    title: str | None = Field(default=None, max_length=200)
    season_or_event: str | None = Field(default=None, max_length=120)
    text: str | None = Field(default=None, max_length=4000)
    discount_percent: str | None = Field(default=None, max_length=3, pattern=r"^\d*$")
    ends_on: str | None = Field(default=None, max_length=10)


class CampaignRequest(BaseModel):
    title: str = Field(..., min_length=2, max_length=200)
    season_or_event: str = Field(..., min_length=2, max_length=120)
    text: str = Field(..., min_length=2, max_length=4000)


class Offer(BaseModel):
    """Desconto para todos os produtos. O sistema cria o cupom de cada cliente no carrinho."""

    discount_percent: int | None = Field(default=None, ge=1, le=site.MAX_DISCOUNT_PERCENT)
    ends_on: date | None = None

    def options(self) -> dict[str, Any]:
        return {
            "discount_percent": self.discount_percent,
            "ends_on": self.ends_on.isoformat() if self.ends_on else None,
        }

    @model_validator(mode="after")
    def _check_offer(self) -> Offer:
        if problem := site.check_offer(self.options()):
            raise ValueError(problem)
        return self


class NewCampaignRequest(CampaignRequest, Offer):
    pass


class SiteCampaignRequest(Offer):
    active: bool
    headline: str = Field(..., min_length=2, max_length=90)
    badge: str = Field(default="", max_length=18)
    palette: str = Field(..., max_length=24)
    uses_per_customer: int | None = Field(default=1, ge=1, le=100)
    # Codigo do autenticador, exigido para colocar um desconto no ar
    code: str | None = Field(default=None, max_length=32)


_history = TypeAdapter(list[HistoryItem])
_drafts = TypeAdapter(list[Draft])


def _read_json(adapter: TypeAdapter[Any], raw: str, limit: int) -> list[dict[str, Any]]:
    try:
        return [item.model_dump(exclude_none=True) for item in adapter.validate_json(raw)][-limit:]
    except ValidationError as exc:
        raise DomainValidationError("Não consegui ler a conversa. Recarregue a página.") from exc


@router.post("/message")
async def send_message(
    request: Request,
    message: str = Form(default="", max_length=4000),
    history: str = Form(default="[]", max_length=100_000),
    drafts: str = Form(default="[]", max_length=60_000),
    photo: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_admin),
) -> dict[str, Any]:
    text = message.strip()
    image = None
    if photo is not None:
        content = await read_upload_bounded(photo, max_bytes=settings.max_upload_size_bytes)
        mime_type = validate_image_upload(
            filename=photo.filename or "foto.jpg",
            content=content,
            max_size_bytes=settings.max_upload_size_bytes,
        )
        image = (content, mime_type)
    if not text and image is None:
        raise DomainValidationError("Escreva uma mensagem ou envie uma foto.")
    return await run_in_threadpool(
        run_admin_assistant,
        db,
        settings,
        message=text,
        history=_read_json(_history, history, 20),
        drafts=_read_json(_drafts, drafts, 6),
        image=image,
        llm=getattr(request.app.state, "admin_assistant_llm", None),
    )


def _serialize(db: Session, campaign: Campaign) -> dict[str, Any]:
    options = site.site_options(campaign)
    on_site = site.active_campaign_id(db) == campaign.id
    texts = [campaign.title, campaign.message_template, options["headline"], options["badge"]]
    return {
        "id": campaign.id,
        "title": campaign.title,
        "season_or_event": campaign.season_or_event,
        "text": campaign.message_template,
        "created_at": campaign.created_at.isoformat(),
        "site": {**options, "active": on_site, "expired": on_site and site.is_expired(options)},
        "warnings": site.offer_warnings(texts, options["discount_percent"]),
        "results": campaign_results(db, campaign.id),
    }


def _find(db: Session, campaign_id: int) -> Campaign:
    campaign = db.get(Campaign, campaign_id)
    if (
        campaign is None
        or campaign.status == "cancelled"
        or (campaign.metadata_json or {}).get("source") != SOURCE
    ):
        raise ResourceNotFoundError("Campanha não encontrada.")
    return campaign


def _audit(
    db: Session, request: Request, user: User, action: str, campaign_id: int, title: str, **details: Any
) -> None:
    record_audit_log(
        db,
        action=action,
        entity_type="campaign",
        entity_id=campaign_id,
        actor_user=user,
        actor_channel="admin_web",
        after_data={"title": title, **details},
        **audit_context(request),
    )


@router.get("/campaigns")
def list_campaigns(
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    _user: User = Depends(require_admin),
) -> dict[str, Any]:
    rows = db.scalars(
        select(Campaign).where(Campaign.status != "cancelled").order_by(Campaign.id.desc()).limit(200)
    ).all()
    # Versoes antigas deixavam o chat da loja criar campanha: essas nao entram na lista
    items = [_serialize(db, c) for c in rows if (c.metadata_json or {}).get("source") == SOURCE]
    return {
        "items": items,
        "palettes": site.palette_options(),
        # Sem WhatsApp ligado o cliente nao consegue confirmar o numero, e o cupom com limite nao sai
        "can_confirm_phone": can_start_conversation(*build_whatsapp_sender(db, settings)),
    }


@router.post("/campaigns", status_code=status.HTTP_201_CREATED)
def create_campaign(
    payload: NewCampaignRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    saved = prepare_campaign_logic(
        db,
        title=payload.title,
        season_or_event=payload.season_or_event,
        message_template=payload.text,
        metadata={"source": SOURCE, "site": payload.options()},
    )
    _audit(db, request, user, "campaign.created", saved["campaign_id"], payload.title)
    db.commit()
    return _serialize(db, _find(db, saved["campaign_id"]))


@router.put("/campaigns/{campaign_id}")
def update_campaign(
    campaign_id: int,
    payload: CampaignRequest,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    campaign = _find(db, campaign_id)
    campaign.title = payload.title.strip()
    campaign.season_or_event = payload.season_or_event.strip()
    campaign.message_template = payload.text.strip()
    _audit(db, request, user, "campaign.updated", campaign_id, payload.title)
    db.commit()
    invalidate_store_settings_cache(db)
    return _serialize(db, campaign)


@router.put("/campaigns/{campaign_id}/site")
def set_site_campaign(
    campaign_id: int,
    payload: SiteCampaignRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    campaign = _find(db, campaign_id)
    if payload.palette != site.SITE_COLORS and payload.palette not in site.PALETTES:
        raise DomainValidationError("Escolha uma das cores da lista.")
    options = {
        "headline": payload.headline.strip(),
        "badge": payload.badge.strip(),
        "palette": payload.palette,
        "uses_per_customer": payload.uses_per_customer,
        **payload.options(),
    }
    if payload.active and site.is_expired(options):
        raise DomainValidationError("A data final já passou. Escolha outra ou deixe em branco.")
    if payload.active and payload.discount_percent:
        # Desconto mexe no preco da loja inteira. Tirar do ar nao pede codigo: precisa ser rapido
        require_fresh_second_factor(
            request, db, settings, user, payload.code or "", failed_action="campaign.offer_2fa_failed"
        )
    campaign.metadata_json = {**(campaign.metadata_json or {}), "site": options}
    if payload.active:
        site.set_active_campaign(db, campaign.id, actor=user)
    elif site.active_campaign_id(db) == campaign.id:
        site.set_active_campaign(db, 0, actor=user)
    action = "campaign.site_on" if payload.active else "campaign.site_off"
    _audit(
        db, request, user, action, campaign_id, campaign.title,
        discount_percent=payload.discount_percent, ends_on=options["ends_on"],
        uses_per_customer=payload.uses_per_customer,
    )
    db.commit()
    offer = site.live_offer(db)
    if offer is not None and offer.campaign_id == campaign_id:
        sync_issued_coupons(db, offer)
        db.commit()
    invalidate_store_settings_cache(db)
    return _serialize(db, campaign)


@router.delete("/campaigns/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_campaign(
    campaign_id: int,
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> Response:
    campaign = _find(db, campaign_id)
    campaign.status = "cancelled"
    if site.active_campaign_id(db) == campaign_id:
        site.set_active_campaign(db, 0, actor=user)
    _audit(db, request, user, "campaign.removed", campaign_id, campaign.title)
    db.commit()
    invalidate_store_settings_cache(db)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
