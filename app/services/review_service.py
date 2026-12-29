"""Avaliacoes de produto: so de quem comprou e recebeu, visiveis depois de aprovadas."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import Order, OrderItem, Product, ProductReview, User
from app.exceptions import DomainValidationError, ResourceNotFoundError


def _received_order_id(db: Session, *, user_id: int, product_id: int) -> int | None:
    return db.scalar(
        select(Order.id)
        .join(OrderItem, OrderItem.order_id == Order.id)
        .where(
            Order.user_id == user_id, OrderItem.product_id == product_id, Order.status == "delivered"
        )
        .order_by(Order.id.desc())
        .limit(1)
    )


def create_review(
    db: Session, *, user: User, product_id: int, rating: int, comment: str | None
) -> ProductReview:
    order_id = _received_order_id(db, user_id=user.id, product_id=product_id)
    if order_id is None:
        raise DomainValidationError("Você pode avaliar depois de receber o produto.")
    review = ProductReview(
        product_id=product_id,
        user_id=user.id,
        order_id=order_id,
        rating=rating,
        comment=" ".join((comment or "").split()) or None,
        status="pending",
    )
    db.add(review)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise DomainValidationError("Você já avaliou este produto.") from exc
    return review


def reviewable_products(db: Session, *, user_id: int) -> list[dict[str, Any]]:
    """Produtos recebidos que a pessoa ainda nao avaliou."""
    rows = db.execute(
        select(Product.id, Product.name)
        .join(OrderItem, OrderItem.product_id == Product.id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.user_id == user_id,
            Order.status == "delivered",
            ~select(ProductReview.id)
            .where(ProductReview.user_id == user_id, ProductReview.product_id == Product.id)
            .exists(),
        )
        .distinct()
        .order_by(Product.name)
    ).all()
    return [{"id": product_id, "name": name} for product_id, name in rows]


def product_reviews(db: Session, *, product_id: int) -> dict[str, Any]:
    """Media e comentarios aprovados. Mostra so o primeiro nome de quem avaliou."""
    approved = (ProductReview.product_id == product_id, ProductReview.status == "approved")
    average, total = db.execute(
        select(func.avg(ProductReview.rating), func.count(ProductReview.id)).where(*approved)
    ).one()
    rows = db.execute(
        select(ProductReview, User.full_name)
        .join(User, User.id == ProductReview.user_id)
        .where(*approved)
        .order_by(ProductReview.id.desc())
        .limit(20)
    ).all()
    return {
        "average": round(float(average or 0), 1),
        "total": total,
        "items": [
            {
                "rating": review.rating,
                "comment": review.comment,
                "author": (name or "Cliente").split()[0],
                "date": review.created_at.strftime("%d/%m/%Y"),
            }
            for review, name in rows
        ],
    }


def list_reviews(db: Session, *, status: str) -> list[dict[str, Any]]:
    rows = db.execute(
        select(ProductReview, User.full_name, Product.name)
        .join(User, User.id == ProductReview.user_id)
        .join(Product, Product.id == ProductReview.product_id)
        .where(ProductReview.status == status)
        .order_by(ProductReview.id.desc())
        .limit(100)
    ).all()
    return [
        {
            "id": review.id,
            "product": product,
            "customer": customer,
            "rating": review.rating,
            "comment": review.comment,
            "status": review.status,
        }
        for review, customer, product in rows
    ]


def moderate_review(db: Session, *, review_id: int, status: str) -> ProductReview:
    """Nao faz commit: quem chama grava junto com a auditoria."""
    review = db.get(ProductReview, review_id)
    if review is None:
        raise ResourceNotFoundError("Avaliação não encontrada.")
    review.status = status
    return review
