"""Agenda de entregas e recebimentos, em janelas de 2 horas."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database.models import Customer, Delivery, Order, User
from app.exceptions import (
    AuthorizationError,
    DomainValidationError,
    ResourceNotFoundError,
)
from app.services import rbac_service
from app.services.google_calendar_service import (
    cancel_google_delivery_event,
    create_or_update_delivery_event,
    get_active_google_connection,
    list_google_busy_slots,
)
from app.services.operations.common import (
    DELIVERY_CLOSE_HOUR,
    DELIVERY_OPEN_HOUR,
    DELIVERY_SLOT_DURATION_MINUTES,
    _acquire_pg_delivery_advisory_lock,
    _ensure_utc,
    _is_delivery_idempotency_integrity_error,
    _is_delivery_overlap_integrity_error,
    acquire_delivery_day_lock,
)
from app.services.staff_notifications import (
    build_purchasing_delivery_message,
    dispatch_staff_notification,
)
from app.timezone_utils import normalize_wall_time_to_utc_slot


def _find_conflicting_deliveries(
    db: Session,
    *,
    requested_start: datetime,
    requested_end: datetime,
    exclude_delivery_id: int | None = None,
    for_update: bool = False,
) -> list[Delivery]:
    """Busca agendamentos ativos que conflitam com a janela exclusiva de 2 horas."""
    start_utc = normalize_wall_time_to_utc_slot(requested_start)
    end_utc = normalize_wall_time_to_utc_slot(requested_end)

    stmt = select(Delivery).where(
        and_(
            Delivery.status.in_(["scheduled", "rescheduled", "in_transit"]),
            Delivery.scheduled_start < end_utc,
            Delivery.scheduled_end > start_utc,
        )
    )
    if exclude_delivery_id is not None:
        stmt = stmt.where(Delivery.id != exclude_delivery_id)
    if for_update:
        stmt = stmt.with_for_update()

    return list(db.scalars(stmt.order_by(Delivery.scheduled_start.asc())).all())


def _validate_delivery_window(scheduled_start: datetime) -> tuple[datetime, datetime]:
    """Valida horario de recebimento em Brasilia (08h as 18h) e calcula janela exclusiva de 2 horas."""
    start_utc = normalize_wall_time_to_utc_slot(scheduled_start)
    if start_utc.hour < DELIVERY_OPEN_HOUR or start_utc.hour >= DELIVERY_CLOSE_HOUR:
        raise DomainValidationError(
            f"Os agendamentos devem ocorrer entre {DELIVERY_OPEN_HOUR:02d}:00 e {DELIVERY_CLOSE_HOUR - 1:02d}:00 (horário de Brasília).",
            details={"requested_hour": start_utc.hour},
        )
    end_utc = start_utc + timedelta(minutes=DELIVERY_SLOT_DURATION_MINUTES)
    return start_utc, end_utc


def _occupied_slots(
    existing: list[Delivery], google_busy: list[tuple[datetime, datetime]]
) -> list[dict[str, Any]]:
    """Horarios da loja e, sem repetir, os compromissos que so existem no Google Calendar."""
    occupied: list[dict[str, Any]] = []
    for ex in existing:
        s_utc = _ensure_utc(ex.scheduled_start)
        e_utc = _ensure_utc(ex.scheduled_end)
        occupied.append(
            {
                "delivery_id": ex.id,
                "start": s_utc.isoformat(),
                "end": e_utc.isoformat(),
                "slot_time": s_utc.strftime("%H:%M"),
                "end_time": e_utc.strftime("%H:%M"),
                "status": ex.status,
                "notes": ex.notes,
                "source": "alphatrix_db",
            }
        )
    for g_start, g_end in google_busy:
        if _overlaps_delivery(existing, g_start, g_end):
            continue
        occupied.append(
            {
                "delivery_id": None,
                "start": g_start.isoformat(),
                "end": g_end.isoformat(),
                "slot_time": g_start.strftime("%H:%M"),
                "end_time": g_end.strftime("%H:%M"),
                "status": "google_busy",
                "notes": "Compromisso no Google Calendar conectado",
                "source": "google_calendar",
            }
        )
    return occupied


def _overlaps_delivery(existing: list[Delivery], start: datetime, end: datetime) -> bool:
    return any(
        _ensure_utc(ex.scheduled_start) < end and _ensure_utc(ex.scheduled_end) > start for ex in existing
    )


def _day_slots(
    target_date: date, existing: list[Delivery], google_busy: list[tuple[datetime, datetime]]
) -> list[dict[str, Any]]:
    """Janelas fixas de 2 em 2 horas no mesmo dia: 08:00, 10:00, 12:00, 14:00, 16:00, 18:00."""
    slots: list[dict[str, Any]] = []
    for hour in range(DELIVERY_OPEN_HOUR, DELIVERY_CLOSE_HOUR, 2):
        slot_start = datetime.combine(target_date, time(hour, 0), tzinfo=timezone.utc)
        slot_end = slot_start + timedelta(minutes=DELIVERY_SLOT_DURATION_MINUTES)
        in_store = _overlaps_delivery(existing, slot_start, slot_end)
        in_google = any(g_start < slot_end and g_end > slot_start for g_start, g_end in google_busy)
        slots.append(
            {
                "time": slot_start.strftime("%H:%M"),
                "end_time": slot_end.strftime("%H:%M"),
                "iso": f"{slot_start.strftime('%Y-%m-%dT%H:%M')}:00Z",
                "available": not (in_store or in_google),
                "source": "google_calendar" if in_google and not in_store else "alphatrix",
            }
        )
    return slots


def check_delivery_schedule_logic(
    db: Session, *, target_date: date, google_transport: Any = None
) -> dict[str, Any]:
    """Retorna todos os horarios livres e ocupados (DB local + Google Calendar, blocos de 2h)."""
    day_start = datetime.combine(target_date, time(0, 0), tzinfo=timezone.utc)
    existing = list(
        db.scalars(
            select(Delivery)
            .where(
                Delivery.status.in_(["scheduled", "rescheduled", "in_transit"]),
                Delivery.scheduled_start >= day_start,
                Delivery.scheduled_start < day_start + timedelta(days=1),
            )
            .order_by(Delivery.scheduled_start.asc())
        ).all()
    )
    google_connected = get_active_google_connection(db) is not None
    google_busy = list_google_busy_slots(
        db, get_settings(), target_date=target_date, transport=google_transport
    )
    slots = _day_slots(target_date, existing, google_busy)
    return {
        "date": target_date.isoformat(),
        "slot_duration_minutes": DELIVERY_SLOT_DURATION_MINUTES,
        "google_calendar_connected": google_connected,
        "available_slots": [slot["iso"].removesuffix(":00Z") for slot in slots if slot["available"]],
        "occupied_slots": _occupied_slots(existing, google_busy),
        "all_slots": slots,
    }


def _slot_conflict(
    db: Session, message: str, details: dict[str, Any], *, start_utc: datetime, google_transport: Any
) -> DomainValidationError:
    """Erro de horario ocupado, ja com os horarios livres daquele dia."""
    suggested = check_delivery_schedule_logic(
        db, target_date=start_utc.date(), google_transport=google_transport
    )
    return DomainValidationError(
        message, details={**details, "available_slots_for_date": suggested["available_slots"]}
    )


def _delivery_payload(
    delivery: Delivery,
    *,
    company_name: str | None,
    driver_name: str | None,
    item_quantity: str | None,
    **extra: Any,
) -> dict[str, Any]:
    """Resposta do agendamento; `extra` leva o que muda em cada caso, como o aviso a equipe."""
    start = _ensure_utc(delivery.scheduled_start)
    end = _ensure_utc(delivery.scheduled_end)
    return {
        "delivery_id": delivery.id,
        "order_id": delivery.order_id,
        "scheduled_start": start.isoformat(),
        "scheduled_end": end.isoformat(),
        "date": start.strftime("%d/%m/%Y"),
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "status": delivery.status,
        "address": delivery.address,
        "company_name": company_name or None,
        "driver_name": driver_name or None,
        "item_quantity": item_quantity or None,
        "supplier_email": delivery.supplier_email,
        "google_event_id": delivery.google_event_id,
        "google_event_link": delivery.google_event_link,
        "google_sync_status": delivery.google_sync_status,
        "notes": delivery.notes,
        **extra,
    }


def _replayed_delivery(
    db: Session, idempotency_key: str | None, supplier: dict[str, str]
) -> dict[str, Any] | None:
    """Resposta do agendamento ja feito com a mesma chave, sem agendar de novo."""
    if not idempotency_key:
        return None
    existing = db.scalar(select(Delivery).where(Delivery.idempotency_key == idempotency_key))
    if existing is None:
        return None
    return _delivery_payload(
        existing,
        **supplier,
        idempotent_replay=True,
        staff_notification={"wuzapi_sent_count": 0, "deliveries": [], "replayed": True},
    )


def _check_order_owner(
    db: Session, order_id: int, *, requesting_user: User | None, customer_id: int | None
) -> None:
    """Somente o titular do pedido ou um administrador pode vincular entrega a um pedido."""
    order = db.get(Order, order_id)
    if order is None:
        raise ResourceNotFoundError(f"Pedido {order_id} não encontrado.", details={"order_id": order_id})
    if requesting_user is not None:
        allowed = rbac_service.is_admin_role(requesting_user.role) or order.user_id == requesting_user.id
    else:
        allowed = customer_id is None or order.customer_id is None or order.customer_id == customer_id
    if not allowed:
        raise AuthorizationError(
            "Você não tem permissão para agendar entrega para o pedido de outro cliente."
        )


def _delivery_notes(supplier: dict[str, str], notes: str | None) -> str | None:
    parts: list[str] = []
    if supplier["company_name"]:
        parts.append(f"Empresa: {supplier['company_name']}")
    if supplier["driver_name"]:
        parts.append(f"Entregador: {supplier['driver_name']}")
    if supplier["item_quantity"]:
        parts.append(f"Quantidade: {supplier['item_quantity']}")
    if supplier["company_name"] or supplier["driver_name"]:
        parts.append("Nota Fiscal: obrigatória no ato do recebimento")
    if notes and notes.strip():
        parts.append(notes.strip())
    return " | ".join(parts) or None


def _save_new_delivery(
    db: Session,
    delivery: Delivery,
    *,
    supplier: dict[str, str],
    start_utc: datetime,
    end_utc: datetime,
    commit: bool,
    google_transport: Any,
) -> dict[str, Any] | None:
    """Grava o agendamento. Devolve a resposta pronta se outro pedido igual gravou primeiro."""
    # Lida antes: depois do rollback o objeto novo nao pertence mais a sessao
    idempotency_key = delivery.idempotency_key
    try:
        db.add(delivery)
        if commit:
            db.commit()
            db.refresh(delivery)
        else:
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        # Corrida na mesma chave de idempotencia: vale o registro ja gravado
        if idempotency_key and _is_delivery_idempotency_integrity_error(exc):
            replay = _replayed_delivery(db, idempotency_key, supplier)
            if replay is not None:
                return replay
        # Restricao de exclusao (PostgreSQL 23P01) ou indice unico de horario ativo
        if _is_delivery_overlap_integrity_error(exc):
            raise _slot_conflict(
                db,
                "Delivery slot conflict: este horário já foi ocupado simultaneamente por outro agendamento. Escolha outra janela disponível.",
                {
                    "requested_start": start_utc.isoformat(),
                    "requested_end": end_utc.isoformat(),
                    "db_constraint_conflict": True,
                },
                start_utc=start_utc,
                google_transport=google_transport,
            ) from exc
        raise
    return None


def schedule_delivery_logic(
    db: Session,
    *,
    scheduled_start: datetime,
    address: str | None = None,
    order_id: int | None = None,
    customer_id: int | None = None,
    company_name: str | None = None,
    driver_name: str | None = None,
    item_quantity: str | None = None,
    supplier_email: str | None = None,
    notes: str | None = None,
    idempotency_key: str | None = None,
    commit: bool = True,
    defer_external_sync: bool = False,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
    requesting_user: User | None = None,
) -> dict[str, Any]:
    """Marca um horario na agenda e avisa quem cuida dela.

    A vaga e conferida com o dia travado: dois pedidos ao mesmo tempo nao ficam na mesma janela.
    Google Agenda e WhatsApp so entram depois de gravar, para nao segurar o banco esperando a internet.
    """
    supplier = {
        "company_name": (company_name or "").strip(),
        "driver_name": (driver_name or "").strip(),
        "item_quantity": (item_quantity or "").strip(),
    }
    cleaned_idem = (idempotency_key or "").strip()[:128] or None
    cleaned_address = (address or "").strip() or (
        "Recebimento na loja — Setor de Estoque" if supplier["company_name"] else ""
    )
    if len(cleaned_address) < 8:
        raise DomainValidationError("Informe o endereço ou o nome da empresa responsável pela entrega")

    start_utc, end_utc = _validate_delivery_window(scheduled_start)
    replay = _replayed_delivery(db, cleaned_idem, supplier)
    if replay is not None:
        return replay
    if order_id is not None:
        _check_order_owner(db, order_id, requesting_user=requesting_user, customer_id=customer_id)

    def occupied(conflicts: list[Delivery], *, in_google: bool) -> DomainValidationError:
        return _slot_conflict(
            db,
            "Delivery slot conflict: já existe um recebimento ou compromisso agendado nesse intervalo exclusivo de 2 horas.",
            {
                "requested_start": start_utc.isoformat(),
                "requested_end": end_utc.isoformat(),
                "conflicting_delivery_ids": [c.id for c in conflicts],
                "google_calendar_conflict": in_google,
            },
            start_utc=start_utc,
            google_transport=google_transport,
        )

    resolved_settings = settings or get_settings()
    google_busy = list_google_busy_slots(
        db, resolved_settings, target_date=start_utc.date(), transport=google_transport
    )
    if any(g_start < end_utc and g_end > start_utc for g_start, g_end in google_busy):
        raise occupied([], in_google=True)

    day_key = start_utc.date().isoformat()
    with acquire_delivery_day_lock(day_key):
        if commit and not db.new and not db.dirty and not db.deleted:
            db.rollback()
        _acquire_pg_delivery_advisory_lock(db, day_key)
        conflicts = _find_conflicting_deliveries(
            db, requested_start=start_utc, requested_end=end_utc, for_update=True
        )
        if conflicts:
            raise occupied(conflicts, in_google=False)

        delivery = Delivery(
            order_id=order_id,
            customer_id=customer_id,
            scheduled_start=start_utc,
            scheduled_end=end_utc,
            status="scheduled",
            address=cleaned_address,
            supplier_email=(supplier_email or "").strip() or None,
            notes=_delivery_notes(supplier, notes),
            idempotency_key=cleaned_idem,
        )
        replay = _save_new_delivery(
            db,
            delivery,
            supplier=supplier,
            start_utc=start_utc,
            end_utc=end_utc,
            commit=commit,
            google_transport=google_transport,
        )
        if replay is not None:
            return replay

    if defer_external_sync:
        return _delivery_payload(
            delivery, **supplier, staff_notification={"wuzapi_sent_count": 0, "deliveries": []}
        )
    return sync_delivery_external_notifications(
        db,
        delivery_id=delivery.id,
        **supplier,
        google_transport=google_transport,
        wuzapi_transport=wuzapi_transport,
        settings=resolved_settings,
        commit=commit,
    )


def sync_delivery_external_notifications(
    db: Session,
    *,
    delivery_id: int,
    company_name: str | None = None,
    driver_name: str | None = None,
    item_quantity: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Google Agenda e WhatsApp, ja com o horario gravado."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None or delivery.kind == "block":
        raise ResourceNotFoundError(
            "Entrega não encontrada.", details={"delivery_id": delivery_id}
        )

    resolved_settings = settings or get_settings()
    cleaned_company = (company_name or "").strip() or None
    cleaned_driver = (driver_name or "").strip() or None
    cleaned_qty = (item_quantity or "").strip() or None

    cal_sync = create_or_update_delivery_event(
        db,
        resolved_settings,
        delivery,
        company_name=cleaned_company,
        driver_name=cleaned_driver,
        item_quantity=cleaned_qty,
        transport=google_transport,
        commit=commit,
    )

    date_lbl = _ensure_utc(delivery.scheduled_start).strftime("%d/%m/%Y")
    start_lbl = _ensure_utc(delivery.scheduled_start).strftime("%H:%M")
    end_lbl = _ensure_utc(delivery.scheduled_end).strftime("%H:%M")
    purchasing_alert = build_purchasing_delivery_message(
        delivery_id=delivery.id,
        date_label=date_lbl,
        start_time=start_lbl,
        end_time=end_lbl,
        company_name=cleaned_company,
        driver_name=cleaned_driver,
        item_quantity=cleaned_qty,
        google_calendar_link=cal_sync.get("google_event_link"),
    )
    staff_notif = dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=purchasing_alert,
        reference_code=f"DEL-{delivery.id}",
        db=db,
        settings=resolved_settings,
        wuzapi_transport=wuzapi_transport,
        commit=commit,
    )

    return _delivery_payload(
        delivery,
        company_name=cleaned_company,
        driver_name=cleaned_driver,
        item_quantity=cleaned_qty,
        staff_notification=staff_notif,
    )


def _can_reschedule(
    db: Session, delivery: Delivery, *, requesting_user: User | None, requesting_customer_id: int | None
) -> bool:
    """Entrega de um cliente so muda pelo proprio cliente ou por um administrador."""
    if delivery.customer_id is None:
        return True
    if requesting_customer_id is not None and delivery.customer_id == requesting_customer_id:
        return True
    if requesting_user is None:
        return False
    if rbac_service.is_admin_role(requesting_user.role):
        return True
    customer = db.get(Customer, delivery.customer_id)
    if customer is not None and customer.user_id == requesting_user.id:
        return True
    order = db.get(Order, delivery.order_id) if delivery.order_id is not None else None
    return order is not None and order.user_id == requesting_user.id


def _move_delivery(
    db: Session,
    delivery: Delivery,
    *,
    start_utc: datetime,
    end_utc: datetime,
    notes: str | None,
    google_transport: Any,
) -> None:
    """Confere e grava o novo horario com o dia travado, para duas mudancas nao pegarem a mesma janela."""
    day_key = start_utc.date().isoformat()
    with acquire_delivery_day_lock(day_key):
        _acquire_pg_delivery_advisory_lock(db, day_key)
        conflicts = _find_conflicting_deliveries(
            db,
            requested_start=start_utc,
            requested_end=end_utc,
            exclude_delivery_id=delivery.id,
            for_update=True,
        )
        if conflicts:
            raise _reschedule_conflict(
                db,
                delivery,
                conflicts,
                in_google=False,
                start_utc=start_utc,
                google_transport=google_transport,
            )

        delivery.scheduled_start = start_utc
        delivery.scheduled_end = end_utc
        delivery.status = "rescheduled"
        if notes:
            delivery.notes = f"{delivery.notes} | Reagendamento: {notes}" if delivery.notes else notes
        try:
            db.commit()
            db.refresh(delivery)
        except IntegrityError as exc:
            db.rollback()
            if _is_delivery_overlap_integrity_error(exc):
                raise _slot_conflict(
                    db,
                    "Reschedule conflict: este horário já foi ocupado simultaneamente por outro agendamento. Escolha outra janela disponível.",
                    {
                        "delivery_id": delivery.id,
                        "requested_start": start_utc.isoformat(),
                        "db_constraint_conflict": True,
                    },
                    start_utc=start_utc,
                    google_transport=google_transport,
                ) from exc
            raise


def _reschedule_conflict(
    db: Session,
    delivery: Delivery,
    conflicts: list[Delivery],
    *,
    in_google: bool,
    start_utc: datetime,
    google_transport: Any,
) -> DomainValidationError:
    return _slot_conflict(
        db,
        "Reschedule conflict: já existe outro recebimento agendado nesse intervalo exclusivo de 2 horas.",
        {
            "delivery_id": delivery.id,
            "requested_start": start_utc.isoformat(),
            "conflicting_delivery_ids": [c.id for c in conflicts],
            "google_calendar_conflict": in_google,
        },
        start_utc=start_utc,
        google_transport=google_transport,
    )


def _announce_reschedule(
    db: Session, delivery: Delivery, *, settings: Any, google_transport: Any, wuzapi_transport: Any
) -> None:
    """Atualiza o Google Calendar e avisa o setor de compras."""
    cal_sync = create_or_update_delivery_event(db, settings, delivery, transport=google_transport)
    start = _ensure_utc(delivery.scheduled_start)
    message = build_purchasing_delivery_message(
        delivery_id=delivery.id,
        date_label=start.strftime("%d/%m/%Y"),
        start_time=start.strftime("%H:%M"),
        end_time=_ensure_utc(delivery.scheduled_end).strftime("%H:%M"),
        company_name=None,
        driver_name=None,
        item_quantity=None,
        google_calendar_link=cal_sync.get("google_event_link"),
    )
    dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=f"REAGENDAMENTO\n{message}",
        reference_code=f"DEL-{delivery.id}",
        db=db,
        settings=settings,
        wuzapi_transport=wuzapi_transport,
    )


def reschedule_delivery_logic(
    db: Session,
    *,
    delivery_id: int,
    new_scheduled_start: datetime,
    notes: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
    settings: Any = None,
    requesting_user: User | None = None,
    requesting_customer_id: int | None = None,
) -> dict[str, Any]:
    """Muda o recebimento de horario e atualiza Google Agenda e WhatsApp."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None or delivery.kind == "block":
        raise ResourceNotFoundError(
            "Entrega não encontrada.", details={"delivery_id": delivery_id}
        )
    if not _can_reschedule(
        db, delivery, requesting_user=requesting_user, requesting_customer_id=requesting_customer_id
    ):
        raise AuthorizationError("Você não tem permissão para reagendar a entrega de outro cliente.")
    if delivery.status in {"delivered", "cancelled"}:
        raise DomainValidationError(
            "Esta entrega já foi concluída ou cancelada e não pode ser remarcada."
        )

    resolved_settings = settings or get_settings()
    start_utc, end_utc = _validate_delivery_window(new_scheduled_start)
    previous = (_ensure_utc(delivery.scheduled_start), _ensure_utc(delivery.scheduled_end))
    google_busy = list_google_busy_slots(
        db, resolved_settings, target_date=start_utc.date(), transport=google_transport
    )
    # O compromisso desta mesma entrega no Google nao conta como conflito
    if any(
        busy[0] < end_utc and busy[1] > start_utc and not (delivery.google_event_id and tuple(busy) == previous)
        for busy in google_busy
    ):
        raise _reschedule_conflict(
            db, delivery, [], in_google=True, start_utc=start_utc, google_transport=google_transport
        )

    _move_delivery(
        db, delivery, start_utc=start_utc, end_utc=end_utc, notes=notes, google_transport=google_transport
    )
    _announce_reschedule(
        db,
        delivery,
        settings=resolved_settings,
        google_transport=google_transport,
        wuzapi_transport=wuzapi_transport,
    )
    return {
        "delivery_id": delivery.id,
        "previous_start": previous[0].isoformat(),
        "scheduled_start": _ensure_utc(delivery.scheduled_start).isoformat(),
        "scheduled_end": _ensure_utc(delivery.scheduled_end).isoformat(),
        "status": delivery.status,
        "address": delivery.address,
        "google_event_id": delivery.google_event_id,
        "google_event_link": delivery.google_event_link,
        "google_sync_status": delivery.google_sync_status,
        "notes": delivery.notes,
    }


def cancel_delivery_logic(
    db: Session,
    *,
    delivery_id: int,
    reason: str | None = None,
    google_transport: Any = None,
    wuzapi_transport: Any = None,
) -> dict[str, Any]:
    """Cancela o recebimento, tira do Google Agenda e avisa quem cuida dele."""
    delivery = db.get(Delivery, delivery_id)
    if delivery is None or delivery.kind == "block":
        raise ResourceNotFoundError(
            "Entrega não encontrada.", details={"delivery_id": delivery_id}
        )
    if delivery.status == "cancelled":
        return {
            "delivery_id": delivery.id,
            "status": "cancelled",
            "google_sync_status": delivery.google_sync_status,
        }

    settings = get_settings()
    cancel_google_delivery_event(db, settings, delivery, transport=google_transport, commit=False)
    delivery.status = "cancelled"
    if reason and reason.strip():
        delivery.notes = (
            f"{delivery.notes} | Cancelado: {reason.strip()}"
            if delivery.notes
            else f"Cancelado: {reason.strip()}"
        )
    db.commit()
    db.refresh(delivery)

    dispatch_staff_notification(
        department="compras",
        event_type="receiving_delivery",
        message=(
            f"RECEBIMENTO CANCELADO\n"
            f"Agendamento: #{delivery.id}\n"
            f"Janela liberada: {_ensure_utc(delivery.scheduled_start).strftime('%d/%m/%Y %H:%M')}"
        ),
        reference_code=f"DEL-{delivery.id}",
        db=db,
        wuzapi_transport=wuzapi_transport,
    )
    return {
        "delivery_id": delivery.id,
        "status": delivery.status,
        "google_sync_status": delivery.google_sync_status,
    }
