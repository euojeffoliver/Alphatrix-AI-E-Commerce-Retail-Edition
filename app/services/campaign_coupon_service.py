"""Cupom pessoal da campanha: nasce no carrinho, vale so para a conta e some quando a campanha acaba."""

from __future__ import annotations

from decimal import Decimal
import secrets

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import Coupon, Order, User
from app.exceptions import DomainValidationError
from app.schemas.cart import CampaignCoupon
from app.services.pricing_service import coupon_discount
from app.services.site_campaign_service import CampaignOffer, live_offer

# Sem 0, 1, I e O: o cliente pode precisar ler o codigo em voz alta
_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def _new_code(percent: int) -> str:
    return f"{percent}OFF-{''.join(secrets.choice(_ALPHABET) for _ in range(10))}"


def _get_or_create(db: Session, offer: CampaignOffer, user_id: int) -> str:
    mine = select(Coupon.code).where(Coupon.campaign_id == offer.campaign_id, Coupon.user_id == user_id)
    code = db.scalar(mine)
    if code is not None:
        return code
    code = _new_code(offer.percent)
    db.add(
        Coupon(
            code=code,
            kind="percent",
            value=Decimal(offer.percent),
            max_uses_per_customer=offer.uses_per_customer,
            expires_at=offer.ends_at,
            campaign_id=offer.campaign_id,
            user_id=user_id,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        # Outra aba criou primeiro: vale o cupom dela
        db.rollback()
        return db.scalar(mine) or code
    return code


def coupon_for_cart(
    db: Session, *, user: User | None, subtotal: Decimal, ignore_orders: list[int]
) -> CampaignCoupon | None:
    """O desconto da campanha para este carrinho. Quem ainda nao entrou ve o que falta para usar."""
    offer = live_offer(db) if subtotal > 0 else None
    if offer is None:
        return None
    shown = {"percent": offer.percent, "ends_on": offer.ends_on}
    if user is None:
        return CampaignCoupon(
            **shown, status="login", message=f"Entre na sua conta para usar os {offer.percent}% de desconto."
        )
    code = _get_or_create(db, offer, user.id)
    try:
        _, discount = coupon_discount(
            db, code=code, subtotal=subtotal, customer=user, ignore_orders=ignore_orders
        )
    except DomainValidationError as exc:
        if exc.details.get("confirm_phone"):
            message = f"Confirme o seu WhatsApp para usar os {offer.percent}% de desconto."
            return CampaignCoupon(**shown, status="confirm_phone", message=message)
        return CampaignCoupon(**shown, status="unavailable", message=exc.message)
    return CampaignCoupon(
        **shown, status="ready", code=code, discount=discount,
        message=f"Cupom {code}: {offer.percent}% de desconto, só para a sua conta, até {offer.ends_on:%d/%m}.",
    )


def sync_issued_coupons(db: Session, offer: CampaignOffer) -> None:
    """Mantem o registro igual a campanha depois de uma edicao. Nao faz commit."""
    db.execute(
        update(Coupon)
        .where(Coupon.campaign_id == offer.campaign_id)
        .values(value=Decimal(offer.percent), expires_at=offer.ends_at, max_uses_per_customer=offer.uses_per_customer)
    )


def campaign_results(db: Session, campaign_id: int) -> dict[str, float | int]:
    """Quantos pedidos usaram o desconto e quanto ele custou."""
    codes = select(Coupon.code).where(Coupon.campaign_id == campaign_id)
    orders, discount = db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.discount_amount), 0)).where(
            Order.coupon_code.in_(codes), Order.status != "cancelled"
        )
    ).one()
    return {"orders": int(orders), "discount": float(discount)}


def clear_ended_coupons(db: Session) -> int:
    """Apaga cupom de campanha encerrada que ninguem usou. Os usados ficam: sao o historico do pedido."""
    offer = live_offer(db)
    ended = Coupon.campaign_id.is_not(None)
    if offer is not None:
        ended = ended & (Coupon.campaign_id != offer.campaign_id)
    unused = ended & ~select(Order.id).where(Order.coupon_code == Coupon.code).exists()
    # Consulta antes: apagar tomaria a trava de escrita a cada volta, mesmo sem nada para fazer
    if db.scalar(select(Coupon.id).where(unused).limit(1)) is None:
        return 0
    removed = db.execute(delete(Coupon).where(unused).execution_options(synchronize_session=False)).rowcount
    db.commit()
    return int(removed)
