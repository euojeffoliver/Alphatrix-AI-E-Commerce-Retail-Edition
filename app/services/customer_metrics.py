"""Clientes atendidos e conversao do painel inicial: gente de verdade, uma vez cada, dentro do periodo."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, case, func, literal_column, or_, select
from sqlalchemy.orm import Session

from app.database.models import Conversation, Message, Order, Reservation, User
from app.services.operations.common import _phone_key
from app.services.order_admin_service import is_sale
from app.services.rbac_service import PANEL_ROLES

_WHATSAPP = "whatsapp_%"  # whatsapp_wuzapi e whatsapp_meta; o chat do site e "web_whatsapp_sim"

reserved_on_whatsapp = (
    select(Conversation.id)
    .where(Conversation.session_id == Reservation.session_id, Conversation.channel.like(_WHATSAPP))
    .correlate(Reservation)
    .exists()
)
# O pedido e do WhatsApp quando nasceu de uma reserva feita na conversa de la
sold_on_whatsapp = (
    select(Reservation.id)
    .join(Conversation, Conversation.session_id == Reservation.session_id)
    .where(Reservation.order_id == Order.id, Conversation.channel.like(_WHATSAPP))
    .correlate(Order)
    .exists()
)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def people_metrics(
    db: Session, *, start: datetime, windows: Sequence[tuple[datetime, datetime]], channel: str
) -> dict[str, Any]:
    """Quem conversou ou comprou no periodo, e quantos dos que conversaram compraram depois."""
    sales = db.execute(
        select(Order.user_id, Order.created_at, User.phone, sold_on_whatsapp)
        .join(User, User.id == Order.user_id)
        .where(Order.created_at >= start, is_sale)
    ).all()
    # A conversao olha qualquer compra: muita gente conversa no WhatsApp e paga no site
    in_channel = [row for row in sales if channel == "all" or bool(row[3]) == (channel == "whatsapp")]
    talks = db.execute(
        select(
            Conversation.id, Conversation.channel, Conversation.user_id, Conversation.session_id,
            func.min(Message.created_at),
        )
        .join(Message, Message.conversation_id == Conversation.id)
        .outerjoin(User, User.id == Conversation.user_id)
        .where(
            Message.sender == "user",
            Message.created_at >= start,
            # A equipe testando o chat nao e cliente
            or_(User.id.is_(None), func.lower(User.role).not_in(PANEL_ROLES)),
        )
        .group_by(Conversation.id, Conversation.channel, Conversation.user_id, Conversation.session_id)
    ).all()

    # No WhatsApp ninguem entra na conta: a compra se liga pela reserva da conversa ou pelo telefone
    by_session = dict(
        db.execute(
            select(Reservation.session_id, Order.user_id)
            .join(Order, Order.id == Reservation.order_id)
            .where(Order.created_at >= start, is_sale, Reservation.session_id.is_not(None))
        ).tuples().all()
    )
    by_phone = {key: user_id for user_id, _, phone, _ in sales if (key := _phone_key(phone))}

    person_of: dict[int, tuple[str, int]] = {}
    group_of: dict[tuple[str, int], str] = {}
    first_talk: dict[tuple[str, int], datetime] = {}
    for talk_id, talk_channel, user_id, session_id, first in talks:
        on_whatsapp = talk_channel.startswith("whatsapp_")
        if channel != "all" and on_whatsapp != (channel == "whatsapp"):
            continue
        if user_id is None:
            user_id = by_session.get(session_id)
        if user_id is None and on_whatsapp:
            user_id = by_phone.get(_phone_key(session_id.rpartition("_")[2]))
        person = ("conversation", talk_id) if user_id is None else ("user", user_id)
        person_of[talk_id] = person
        first_talk[person] = min(first_talk.get(person, _utc(first)), _utc(first))
        if on_whatsapp or person not in group_of:
            group_of[person] = "whatsapp" if on_whatsapp else "site"

    bought = {
        ("user", user_id)
        for user_id, when, *_ in sales
        if ("user", user_id) in first_talk and _utc(when) >= first_talk[("user", user_id)]
    }
    for user_id, *_ in in_channel:
        group_of.setdefault(("user", user_id), "only_bought")

    active: list[set[tuple[str, int]]] = [set() for _ in windows]
    if person_of:
        # Numero escrito no SQL, e nao parametro, como nas categorias do painel
        spot = case(
            *(
                (and_(Message.created_at >= since.astimezone(timezone.utc),
                      Message.created_at < until.astimezone(timezone.utc)), literal_column(str(index)))
                for index, (since, until) in enumerate(windows)
            ),
            else_=literal_column("-1"),
        ).label("spot")
        for talk_id, index in db.execute(
            select(Message.conversation_id, spot)
            .where(Message.sender == "user", Message.created_at >= start)
            .distinct()
        ):
            if index >= 0 and talk_id in person_of:
                active[index].add(person_of[talk_id])
    for user_id, when, *_ in in_channel:
        for index, (since, until) in enumerate(windows):
            if since <= _utc(when) < until:
                active[index].add(("user", user_id))

    groups = list(group_of.values())
    return {
        "customers": len(groups),
        "whatsapp": groups.count("whatsapp"),
        "site": groups.count("site"),
        "only_bought": groups.count("only_bought"),
        "talked": len(first_talk),
        "bought_after_talking": len(bought),
        "by_window": [len(people) for people in active],
    }
