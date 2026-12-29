"""Integracao Google Calendar via OAuth2: conexao de conta, checagem FreeBusy, eventos e sync."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import logging
import threading
import time as _time_mod
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.base import utc_now
from app.database.models import Delivery, GoogleCalendarConnection, User
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    ExternalServiceError,
)
from app.logging_config import redact_sensitive_text
from app.services.security import (
    create_challenge_token,
    decrypt_secret,
    encrypt_secret,
    verify_challenge_token,
)

logger = logging.getLogger(__name__)

_GOOGLE_AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_ENDPOINT = "https://www.googleapis.com/oauth2/v2/userinfo"
_GOOGLE_CALENDAR_API = "https://www.googleapis.com/calendar/v3"
_FREEBUSY_CACHE_TTL_SECONDS = 45.0
_FREEBUSY_CACHE_LOCK = threading.RLock()
_FREEBUSY_CACHE: dict[tuple[str, str], tuple[float, list[tuple[datetime, datetime]]]] = {}


def clear_google_busy_cache(target_date: date | None = None) -> None:
    """Limpa cache FreeBusy apos criacao/cancelamento de eventos no Google Calendar."""
    with _FREEBUSY_CACHE_LOCK:
        if target_date is None:
            _FREEBUSY_CACHE.clear()
        else:
            date_iso = target_date.isoformat()
            for key in [k for k in _FREEBUSY_CACHE if k[1] == date_iso]:
                _FREEBUSY_CACHE.pop(key, None)

_GOOGLE_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.readonly "
    "openid email"
)


def _store_tz(settings: Settings) -> ZoneInfo:
    try:
        return ZoneInfo(settings.google_calendar_timezone or "America/Sao_Paulo")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def _wall_clock_to_store_aware(dt: datetime, settings: Settings) -> datetime:
    """14h na agenda e 14h na loja, qualquer que seja o fuso do servidor."""
    tz = _store_tz(settings)
    return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, tzinfo=tz)


def _require_oauth_credentials(settings: Settings) -> tuple[str, str]:
    if not settings.is_google_oauth_configured or settings.google_oauth_client_secret is None:
        raise ConfigurationError(
            "Google OAuth2 não configurado. Defina GOOGLE_OAUTH_CLIENT_ID e GOOGLE_OAUTH_CLIENT_SECRET no arquivo .env.",
            details={"env_vars": ["GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"]},
        )
    return (
        str(settings.google_oauth_client_id).strip(),
        settings.google_oauth_client_secret.get_secret_value().strip(),
    )


def build_google_authorize_url(
    settings: Settings,
    *,
    user_id: int,
    redirect_uri: str,
) -> tuple[str, str]:
    """Gera URL de consentimento OAuth2 do Google com token `state` HMAC anti-CSRF."""
    client_id, _ = _require_oauth_credentials(settings)
    state_token = create_challenge_token(
        user_id=user_id,
        purpose="google_oauth_state",
        settings=settings,
        ttl_seconds=600,
    )
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": _GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state_token,
    }
    return f"{_GOOGLE_AUTH_ENDPOINT}?{urlencode(params)}", state_token


def complete_google_oauth_callback(
    db: Session,
    settings: Settings,
    *,
    code: str,
    state: str,
    admin_user: User,
    redirect_uri: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Volta do login do Google: confere que foi este administrador quem pediu e guarda os tokens cifrados."""
    payload = verify_challenge_token(
        state,
        expected_purpose="google_oauth_state",
        settings=settings,
        db=db,
        consume=True,
    )
    if payload is None or int(payload["sub"]) != admin_user.id:
        raise AuthorizationError("Parâmetro state do Google OAuth inválido ou expirado.")

    client_id, client_secret = _require_oauth_credentials(settings)

    try:
        with httpx.Client(timeout=15.0, transport=transport) as client:
            token_resp = client.post(
                _GOOGLE_TOKEN_ENDPOINT,
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
            token_data = token_resp.json()
            if token_resp.status_code >= 400 or "access_token" not in token_data:
                raise ExternalServiceError(
                    f"Erro ao trocar código Google OAuth: {token_data.get('error_description') or token_data.get('error') or token_resp.status_code}"
                )

            access_token = str(token_data["access_token"])
            refresh_token = str(token_data.get("refresh_token") or "")
            expires_in = int(token_data.get("expires_in") or 3600)

            user_resp = client.get(
                _GOOGLE_USERINFO_ENDPOINT,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_info = user_resp.json() if user_resp.status_code == 200 else {}
            connected_email = str(user_info.get("email") or admin_user.email)
    except ExternalServiceError:
        raise
    except (httpx.HTTPError, ValueError, KeyError, OSError) as exc:
        raise ExternalServiceError(
            f"Falha na autenticação Google Calendar: {redact_sensitive_text(str(exc))[:180]}"
        ) from exc

    existing = db.scalar(select(GoogleCalendarConnection).order_by(GoogleCalendarConnection.id.asc()))
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    if existing is None:
        conn = GoogleCalendarConnection(
            connected_email=connected_email,
            calendar_id="primary",
            access_token_enc=encrypt_secret(access_token, settings),
            refresh_token_enc=encrypt_secret(refresh_token, settings) if refresh_token else None,
            token_expires_at=expires_at,
            scopes=str(token_data.get("scope") or _GOOGLE_SCOPES),
            is_active=True,
            last_sync_at=utc_now(),
            last_error=None,
        )
        db.add(conn)
    else:
        existing.connected_email = connected_email
        existing.access_token_enc = encrypt_secret(access_token, settings)
        if refresh_token:
            existing.refresh_token_enc = encrypt_secret(refresh_token, settings)
        existing.token_expires_at = expires_at
        existing.scopes = str(token_data.get("scope") or _GOOGLE_SCOPES)
        existing.is_active = True
        existing.last_sync_at = utc_now()
        existing.last_error = None
        conn = existing

    db.commit()
    db.refresh(conn)
    return get_google_connection_status(db, settings)


def get_active_google_connection(db: Session) -> GoogleCalendarConnection | None:
    return db.scalar(
        select(GoogleCalendarConnection)
        .where(GoogleCalendarConnection.is_active.is_(True))
        .order_by(GoogleCalendarConnection.id.asc())
    )


def get_google_connection_status(db: Session, settings: Settings) -> dict[str, Any]:
    conn = get_active_google_connection(db)
    return {
        "oauth_app_configured": settings.is_google_oauth_configured,
        "connected": conn is not None,
        "connected_email": conn.connected_email if conn else None,
        "calendar_id": conn.calendar_id if conn else "primary",
        "timezone": settings.google_calendar_timezone,
        "last_sync_at": conn.last_sync_at.isoformat() if conn and conn.last_sync_at else None,
        "last_error": conn.last_error if conn else None,
    }


def disconnect_google_calendar(db: Session) -> dict[str, Any]:
    rows = db.scalars(select(GoogleCalendarConnection)).all()
    for row in rows:
        row.is_active = False
    db.commit()
    return {"connected": False}


def _ensure_valid_access_token(
    db: Session,
    settings: Settings,
    conn: GoogleCalendarConnection,
    *,
    transport: httpx.BaseTransport | None = None,
) -> str:
    """Retorna access token valido renovando automaticamente via refresh_token quando expirado."""
    now = datetime.now(timezone.utc)
    exp = conn.token_expires_at
    if exp is not None:
        exp_utc = exp.replace(tzinfo=timezone.utc) if exp.tzinfo is None else exp.astimezone(timezone.utc)
        if exp_utc > now + timedelta(seconds=60):
            token = decrypt_secret(conn.access_token_enc, settings)
            if token:
                return token

    refresh_token = decrypt_secret(conn.refresh_token_enc, settings)
    if not refresh_token:
        token = decrypt_secret(conn.access_token_enc, settings)
        if token:
            return token
        raise ExternalServiceError("Token Google expirado sem refresh_token. Reconecte sua conta Google.")

    client_id, client_secret = _require_oauth_credentials(settings)
    with httpx.Client(timeout=15.0, transport=transport) as client:
        resp = client.post(
            _GOOGLE_TOKEN_ENDPOINT,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        data = resp.json()
        if resp.status_code >= 400 or "access_token" not in data:
            conn.last_error = str(data.get("error_description") or data.get("error") or resp.status_code)[:300]
            db.commit()
            raise ExternalServiceError("Não foi possível renovar a sessão Google Calendar.")
        new_token = str(data["access_token"])
        expires_in = int(data.get("expires_in") or 3600)
        conn.access_token_enc = encrypt_secret(new_token, settings)
        conn.token_expires_at = now + timedelta(seconds=expires_in)
        conn.last_error = None
        db.commit()
        return new_token


def list_google_busy_slots(
    db: Session,
    settings: Settings,
    *,
    target_date: date,
    transport: httpx.BaseTransport | None = None,
) -> list[tuple[datetime, datetime]]:
    """Horarios ocupados do dia na agenda. Se o Google falhar, devolve vazio e vale so a agenda da loja."""
    conn = get_active_google_connection(db)
    if conn is None:
        return []

    cache_key = (conn.calendar_id, target_date.isoformat())
    if transport is None:
        mono_now = _time_mod.monotonic()
        with _FREEBUSY_CACHE_LOCK:
            cached = _FREEBUSY_CACHE.get(cache_key)
            if cached is not None and cached[0] > mono_now:
                return list(cached[1])

    tz = _store_tz(settings)
    day_start_local = datetime.combine(target_date, time(0, 0), tzinfo=tz)
    day_end_local = day_start_local + timedelta(days=1)

    try:
        access_token = _ensure_valid_access_token(db, settings, conn, transport=transport)
        with httpx.Client(timeout=10.0, transport=transport) as client:
            resp = client.post(
                f"{_GOOGLE_CALENDAR_API}/freeBusy",
                headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
                json={
                    "timeMin": day_start_local.isoformat(),
                    "timeMax": day_end_local.isoformat(),
                    "timeZone": settings.google_calendar_timezone,
                    "items": [{"id": conn.calendar_id}],
                },
            )
        if resp.status_code >= 400:
            conn.last_error = f"FreeBusy HTTP {resp.status_code}"
            db.commit()
            return []
        body = resp.json()
        busy_raw = (
            ((body.get("calendars") or {}).get(conn.calendar_id) or {}).get("busy") or []
        )
        intervals: list[tuple[datetime, datetime]] = []
        for item in busy_raw:
            s_raw = item.get("start")
            e_raw = item.get("end")
            if not s_raw or not e_raw:
                continue
            s_local = datetime.fromisoformat(s_raw.replace("Z", "+00:00")).astimezone(tz)
            e_local = datetime.fromisoformat(e_raw.replace("Z", "+00:00")).astimezone(tz)
            # Hora do relogio da loja, para comparar com as janelas das 8h as 18h
            intervals.append(
                (
                    datetime(s_local.year, s_local.month, s_local.day, s_local.hour, s_local.minute, tzinfo=timezone.utc),
                    datetime(e_local.year, e_local.month, e_local.day, e_local.hour, e_local.minute, tzinfo=timezone.utc),
                )
            )
        if transport is None:
            with _FREEBUSY_CACHE_LOCK:
                if len(_FREEBUSY_CACHE) > 256:
                    _FREEBUSY_CACHE.clear()
                _FREEBUSY_CACHE[cache_key] = (_time_mod.monotonic() + _FREEBUSY_CACHE_TTL_SECONDS, list(intervals))
        return intervals
    except Exception as exc:
        logger.warning("Google Calendar FreeBusy check skipped: %s", exc)
        return []


def create_or_update_delivery_event(
    db: Session,
    settings: Settings,
    delivery: Delivery,
    *,
    company_name: str | None = None,
    driver_name: str | None = None,
    item_quantity: str | None = None,
    transport: httpx.BaseTransport | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Leva o recebimento para o Google Agenda. Se o Google falhar, o agendamento da loja continua valendo."""
    conn = get_active_google_connection(db)
    if conn is None:
        delivery.google_sync_status = "not_connected"
        if commit:
            db.commit()
        else:
            db.flush()
        return {"synced": False, "status": "not_connected"}

    start_local = _wall_clock_to_store_aware(delivery.scheduled_start, settings)
    end_local = _wall_clock_to_store_aware(delivery.scheduled_end, settings)

    comp = (company_name or "").strip() or "Fornecedor"
    desc_lines = [
        f"Agendamento #{delivery.id}",
        f"Empresa: {comp}",
        f"Entregador: {(driver_name or '').strip() or 'Não informado'}",
        f"Volumes/Itens: {(item_quantity or '').strip() or 'A conferir'}",
        f"Observações: {delivery.notes or '-'}",
        "Obrigatório: Conferir Nota Fiscal no recebimento.",
    ]
    event_body: dict[str, Any] = {
        "summary": f"Recebimento #{delivery.id} — {comp}",
        "location": delivery.address,
        "description": "\n".join(desc_lines),
        "start": {"dateTime": start_local.isoformat(), "timeZone": settings.google_calendar_timezone},
        "end": {"dateTime": end_local.isoformat(), "timeZone": settings.google_calendar_timezone},
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": 60},
                {"method": "popup", "minutes": 15},
            ],
        },
    }
    attendees = [{"email": conn.connected_email}]
    if delivery.supplier_email and "@" in delivery.supplier_email:
        attendees.append({"email": delivery.supplier_email.strip()})
    event_body["attendees"] = attendees

    try:
        access_token = _ensure_valid_access_token(db, settings, conn, transport=transport)
        headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
        with httpx.Client(timeout=12.0, transport=transport) as client:
            if delivery.google_event_id:
                resp = client.patch(
                    f"{_GOOGLE_CALENDAR_API}/calendars/{conn.calendar_id}/events/{delivery.google_event_id}?sendUpdates=all",
                    headers=headers,
                    json=event_body,
                )
            else:
                resp = client.post(
                    f"{_GOOGLE_CALENDAR_API}/calendars/{conn.calendar_id}/events?sendUpdates=all",
                    headers=headers,
                    json=event_body,
                )
        data = resp.json()
        if resp.status_code >= 400:
            raise ExternalServiceError(str(data.get("error") or resp.status_code))

        delivery.google_event_id = str(data.get("id") or delivery.google_event_id or "")
        delivery.google_event_link = str(data.get("htmlLink") or "")
        delivery.google_sync_status = "synced"
        conn.last_sync_at = utc_now()
        conn.last_error = None
        if commit:
            db.commit()
            db.refresh(delivery)
        else:
            db.flush()
        clear_google_busy_cache(delivery.scheduled_start.date())
        return {
            "synced": True,
            "status": "synced",
            "google_event_id": delivery.google_event_id,
            "google_event_link": delivery.google_event_link,
        }
    except Exception as exc:
        logger.warning("Falha ao sincronizar agendamento #%s no Google Calendar: %s", delivery.id, exc)
        delivery.google_sync_status = "failed"
        conn.last_error = str(exc)[:300]
        if commit:
            db.commit()
        else:
            db.flush()
        return {"synced": False, "status": "failed", "error": str(exc)[:200]}


def cancel_google_delivery_event(
    db: Session,
    settings: Settings,
    delivery: Delivery,
    *,
    transport: httpx.BaseTransport | None = None,
    commit: bool = True,
) -> bool:
    """Remove ou cancela evento correspondente na conta Google conectada."""
    conn = get_active_google_connection(db)
    if conn is None or not delivery.google_event_id:
        delivery.google_sync_status = "cancelled"
        if commit:
            db.commit()
        else:
            db.flush()
        return False

    try:
        access_token = _ensure_valid_access_token(db, settings, conn, transport=transport)
        with httpx.Client(timeout=10.0, transport=transport) as client:
            resp = client.delete(
                f"{_GOOGLE_CALENDAR_API}/calendars/{conn.calendar_id}/events/{delivery.google_event_id}?sendUpdates=all",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        if resp.status_code in {200, 204, 404, 410}:
            delivery.google_sync_status = "cancelled"
            conn.last_sync_at = utc_now()
            if commit:
                db.commit()
            else:
                db.flush()
            clear_google_busy_cache(delivery.scheduled_start.date())
            return True
    except Exception as exc:
        logger.warning("Erro ao cancelar evento Google %s: %s", delivery.google_event_id, exc)
    return False


def sync_deliveries_from_google(
    db: Session,
    settings: Settings,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, int]:
    """Traz para a loja o que mudou direto no Google Agenda: horario novo ou evento apagado."""
    conn = get_active_google_connection(db)
    if conn is None:
        return {"checked": 0, "updated": 0, "cancelled": 0}

    tz = _store_tz(settings)
    access_token = _ensure_valid_access_token(db, settings, conn, transport=transport)
    deliveries = db.scalars(
        select(Delivery).where(
            Delivery.google_event_id.is_not(None),
            Delivery.status.in_(["scheduled", "rescheduled", "in_transit"]),
        )
    ).all()

    checked = 0
    updated = 0
    cancelled = 0

    with httpx.Client(timeout=12.0, transport=transport) as client:
        for deliv in deliveries:
            checked += 1
            resp = client.get(
                f"{_GOOGLE_CALENDAR_API}/calendars/{conn.calendar_id}/events/{deliv.google_event_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code in {404, 410}:
                deliv.status = "cancelled"
                deliv.google_sync_status = "cancelled"
                cancelled += 1
                continue
            if resp.status_code >= 400:
                continue
            ev = resp.json()
            if ev.get("status") == "cancelled":
                deliv.status = "cancelled"
                deliv.google_sync_status = "cancelled"
                cancelled += 1
                continue

            s_dt_raw = (ev.get("start") or {}).get("dateTime")
            e_dt_raw = (ev.get("end") or {}).get("dateTime")
            if s_dt_raw and e_dt_raw:
                s_loc = datetime.fromisoformat(s_dt_raw.replace("Z", "+00:00")).astimezone(tz)
                e_loc = datetime.fromisoformat(e_dt_raw.replace("Z", "+00:00")).astimezone(tz)
                new_start = datetime(
                    s_loc.year, s_loc.month, s_loc.day, s_loc.hour, s_loc.minute, tzinfo=timezone.utc
                )
                new_end = datetime(
                    e_loc.year, e_loc.month, e_loc.day, e_loc.hour, e_loc.minute, tzinfo=timezone.utc
                )
                cur_start = (
                    deliv.scheduled_start.replace(tzinfo=timezone.utc)
                    if deliv.scheduled_start.tzinfo is None
                    else deliv.scheduled_start.astimezone(timezone.utc)
                )
                if new_start != cur_start:
                    deliv.scheduled_start = new_start
                    deliv.scheduled_end = new_end
                    deliv.status = "rescheduled"
                    deliv.google_sync_status = "synced"
                    updated += 1

    conn.last_sync_at = utc_now()
    conn.last_error = None
    db.commit()
    return {"checked": checked, "updated": updated, "cancelled": cancelled}
