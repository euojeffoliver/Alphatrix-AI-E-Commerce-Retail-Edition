"""Cupom de desconto e frete por faixa de CEP. Todo valor e recalculado aqui, nunca vem da tela."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import re

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

from app.database.models import Coupon, Order, ShippingZone, User
from app.exceptions import DomainValidationError
from app.services.cart_service import calculate_shipping_fee, db_has_zones
from app.services.site_campaign_service import live_offer

_CENT = Decimal("0.01")
# O Mercado Pago nao cobra valor zero: o desconto sempre deixa ao menos isto a pagar
_MIN_AFTER_DISCOUNT = Decimal("1.00")
# A tela tira o cupom que deixou de valer e mostra o total novo antes de o cliente confirmar
_REMOVE_COUPON = {"remove_coupon": True}
_CEP_RE = re.compile(r"(?<!\d)(\d{5})-?(\d{3})(?!\d)")


@dataclass(frozen=True)
class OrderPricing:
    subtotal: Decimal
    discount: Decimal
    shipping_fee: Decimal
    coupon_code: str | None

    @property
    def total(self) -> Decimal:
        return (self.subtotal - self.discount + self.shipping_fee).quantize(_CENT)


def normalize_cep(value: str | None) -> int | None:
    """'01310-100' (ou um endereco que contenha o CEP) -> 1310100."""
    matches = _CEP_RE.findall(value or "")
    return int("".join(matches[-1])) if matches else None


def format_cep(value: int) -> str:
    text = f"{value:08d}"
    return f"{text[:5]}-{text[5:]}"


def quote_shipping(db: Session, *, subtotal: Decimal, cep: str | None) -> Decimal:
    """Frete da faixa do CEP. Sem nenhuma faixa cadastrada vale a regra unica da loja."""
    if not db_has_zones(db):
        return calculate_shipping_fee(subtotal)
    number = normalize_cep(cep)
    if number is None:
        raise DomainValidationError("Informe o CEP de entrega com 8 números.")
    # Faixa menor primeiro: uma regra de bairro vence a da cidade
    zone = db.scalar(
        select(ShippingZone)
        .where(ShippingZone.cep_start <= number, ShippingZone.cep_end >= number)
        .order_by(ShippingZone.cep_end - ShippingZone.cep_start, ShippingZone.id)
        .limit(1)
    )
    if zone is None:
        raise DomainValidationError(
            f"Ainda não entregamos no CEP {format_cep(number)}. Você pode retirar na loja."
        )
    if zone.free_above is not None and subtotal >= Decimal(zone.free_above):
        return Decimal("0.00")
    return Decimal(zone.fee).quantize(_CENT)


def _same_person(customer: User) -> ColumnElement[bool]:
    """Outra conta com o mesmo WhatsApp e a mesma pessoa. Vale mesmo sem confirmar o numero:
    senao bastaria pular a confirmacao para usar o cupom de novo."""
    same = User.id == customer.id
    return same | (User.phone == customer.phone) if customer.phone else same


def coupon_uses(
    db: Session,
    code: str | None = None,
    *,
    campaign_id: int | None = None,
    customer: User | None = None,
    ignore_orders: Collection[int] = (),
) -> int:
    """Pedidos cancelados devolvem a vaga. Com `customer`, conta so os usos dele.

    Na campanha cada conta tem o proprio codigo, entao o uso e contado por `campaign_id`.
    """
    same_coupon = (
        Order.coupon_code == code
        if campaign_id is None
        else Order.coupon_code.in_(select(Coupon.code).where(Coupon.campaign_id == campaign_id))
    )
    stmt = select(func.count(Order.id)).where(same_coupon, Order.status != "cancelled")
    if ignore_orders:
        stmt = stmt.where(Order.id.not_in(ignore_orders))
    if customer is not None:
        used = Order.user_id.in_(select(User.id).where(_same_person(customer)))
        if customer.phone:
            used = used | (Order.coupon_phone == customer.phone)
        stmt = stmt.where(used)
    return int(db.scalar(stmt) or 0)


def coupon_discount(
    db: Session,
    *,
    code: str | None,
    subtotal: Decimal,
    customer: User | None = None,
    ignore_orders: Collection[int] = (),
    lock: bool = False,
) -> tuple[str | None, Decimal]:
    """Confere o cupom e calcula o desconto. `lock` segura a linha para os limites valerem.

    `ignore_orders` sao os pedidos abertos deste carrinho: o checkout vai reusar ou cancelar cada um,
    entao eles nao podem tirar a vaga do proprio cliente.
    """
    clean = (code or "").strip().upper()
    if not clean:
        return None, Decimal("0.00")
    stmt = select(Coupon).where(Coupon.code == clean)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    coupon = db.scalar(stmt)
    if coupon is None or not coupon.is_active:
        raise DomainValidationError("Cupom inválido.", details=_REMOVE_COUPON)
    if coupon.campaign_id is not None or coupon.user_id is not None:
        return _campaign_discount(
            db, coupon, subtotal=subtotal, customer=customer, ignore_orders=ignore_orders, lock=lock
        )
    expires_at = coupon.expires_at
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and expires_at <= datetime.now(timezone.utc):
        raise DomainValidationError("Este cupom venceu.", details=_REMOVE_COUPON)
    if subtotal < Decimal(coupon.min_subtotal):
        minimum = f"{Decimal(coupon.min_subtotal):.2f}".replace(".", ",")
        raise DomainValidationError(f"Este cupom vale para compras a partir de R$ {minimum}.")
    if customer is not None and coupon.max_uses_per_customer is not None:
        _require_confirmed_phone(customer)
    if (
        customer is not None
        and coupon.max_uses_per_customer is not None
        and coupon_uses(db, clean, customer=customer, ignore_orders=ignore_orders)
        >= coupon.max_uses_per_customer
    ):
        raise DomainValidationError("Você já usou este cupom.")
    if (
        coupon.max_uses is not None
        and coupon_uses(db, clean, ignore_orders=ignore_orders) >= coupon.max_uses
    ):
        raise DomainValidationError("Este cupom já atingiu o limite de usos.")
    value = Decimal(coupon.value)
    return clean, _limit(subtotal * value / 100 if coupon.kind == "percent" else value, subtotal)


def _limit(discount: Decimal, subtotal: Decimal) -> Decimal:
    return min(discount, max(Decimal("0"), subtotal - _MIN_AFTER_DISCOUNT)).quantize(_CENT)


def _require_confirmed_phone(customer: User) -> None:
    """Sem isto, um numero inventado em outra conta bastaria para usar o cupom de novo."""
    if customer.phone_verified_at is None:
        raise DomainValidationError(
            "Confirme o seu WhatsApp para usar este cupom.", details={"confirm_phone": True}
        )


def _campaign_discount(
    db: Session,
    coupon: Coupon,
    *,
    subtotal: Decimal,
    customer: User | None,
    ignore_orders: Collection[int],
    lock: bool,
) -> tuple[str, Decimal]:
    """Cupom pessoal: so o dono usa, e quem decide o desconto e o prazo e a campanha que esta no ar."""
    if customer is None or coupon.user_id != customer.id:
        # A mesma resposta de um codigo que nao existe: nao confirma que ele e de outra pessoa
        raise DomainValidationError("Cupom inválido.", details=_REMOVE_COUPON)
    if lock:
        # Cada conta tem o proprio cupom; travar a pessoa impede duas contas do mesmo WhatsApp juntas
        db.scalars(select(User.id).where(_same_person(customer)).order_by(User.id).with_for_update()).all()
    offer = live_offer(db)
    if offer is None or offer.campaign_id != coupon.campaign_id:
        raise DomainValidationError("A campanha deste cupom terminou.", details=_REMOVE_COUPON)
    if offer.uses_per_customer is not None:
        _require_confirmed_phone(customer)
        used = coupon_uses(db, campaign_id=offer.campaign_id, customer=customer, ignore_orders=ignore_orders)
        if used >= offer.uses_per_customer:
            raise DomainValidationError("Você já usou o desconto desta campanha.", details=_REMOVE_COUPON)
    return coupon.code, _limit(subtotal * offer.percent / 100, subtotal)


def price_order(
    db: Session,
    *,
    subtotal: Decimal,
    is_store_pickup: bool,
    cep: str | None,
    coupon_code: str | None,
    customer: User | None = None,
    ignore_orders: Collection[int] = (),
    lock_coupon: bool = False,
) -> OrderPricing:
    code, discount = coupon_discount(
        db,
        code=coupon_code,
        subtotal=subtotal,
        customer=customer,
        ignore_orders=ignore_orders,
        lock=lock_coupon,
    )
    fee = (
        Decimal("0.00")
        if is_store_pickup
        else quote_shipping(db, subtotal=subtotal, cep=cep)
    )
    return OrderPricing(subtotal=subtotal, discount=discount, shipping_fee=fee, coupon_code=code)
