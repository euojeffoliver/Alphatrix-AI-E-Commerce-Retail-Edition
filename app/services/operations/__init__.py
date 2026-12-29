"""Pacote modular dos dominios operacionais da ALPHATRIX (estoque, agenda, trocas, RH, campanhas, handoffs)."""

from app.services.operations.campaigns import prepare_campaign_logic
from app.services.operations.common import (
    DELIVERY_CLOSE_HOUR,
    DELIVERY_OPEN_HOUR,
    DELIVERY_SLOT_DURATION_MINUTES,
    MAX_DOWNSELL_ALTERNATIVES,
    _acquire_pg_delivery_advisory_lock,
    _ensure_utc,
    _extract_order_note_field,
    _fold_plain_text,
    _is_delivery_idempotency_integrity_error,
    _is_delivery_overlap_integrity_error,
    _mask_name,
    _mask_phone,
    _meaningful_name_tokens,
    _normalize_phone_digits,
    _phone_matches,
    acquire_delivery_day_lock,
)
from app.services.operations.deliveries import (
    _find_conflicting_deliveries,
    _validate_delivery_window,
    cancel_delivery_logic,
    check_delivery_schedule_logic,
    reschedule_delivery_logic,
    schedule_delivery_logic,
    sync_delivery_external_notifications,
)
from app.services.operations.exchanges import (
    register_exchange_request_logic,
    verify_purchase_for_exchange_logic,
)
from app.services.operations.handoffs import create_human_handoff_logic
from app.services.operations.recommendations import recommend_products_logic
from app.services.operations.recruitment import register_candidate_logic
from app.services.operations.pickups import change_reservation
from app.services.operations.reservations import (
    _can_view_unmasked_reservation_pii,
    _serialize_reservation_lookup,
    convert_reservation_to_online_order,
    create_reservation_logic,
    expire_overdue_reservations,
    get_configured_reservation_ttl_minutes,
    lookup_reservation_logic,
    notify_expiring_reservations,
    quote_reservation,
)

__all__ = [
    "DELIVERY_CLOSE_HOUR",
    "DELIVERY_OPEN_HOUR",
    "DELIVERY_SLOT_DURATION_MINUTES",
    "MAX_DOWNSELL_ALTERNATIVES",
    "acquire_delivery_day_lock",
    "cancel_delivery_logic",
    "check_delivery_schedule_logic",
    "change_reservation",
    "convert_reservation_to_online_order",
    "create_human_handoff_logic",
    "create_reservation_logic",
    "expire_overdue_reservations",
    "get_configured_reservation_ttl_minutes",
    "lookup_reservation_logic",
    "notify_expiring_reservations",
    "quote_reservation",
    "prepare_campaign_logic",
    "recommend_products_logic",
    "register_candidate_logic",
    "register_exchange_request_logic",
    "reschedule_delivery_logic",
    "schedule_delivery_logic",
    "sync_delivery_external_notifications",
    "verify_purchase_for_exchange_logic",
]
