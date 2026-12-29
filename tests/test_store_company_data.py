"""Dados da empresa na aba Website: horario, CEP e prazo valem para o site e para a IA."""

from __future__ import annotations

from datetime import datetime

import pytest

from app.database.session import DatabaseManager
from app.exceptions import DomainValidationError
from app.services import website_branding_service as branding
from app.timezone_utils import (
    BRASILIA_TZ,
    format_brasilia_clock_context,
    format_opening_hours,
    validate_store_visit_schedule_brasilia,
)


@pytest.fixture()
def db(tmp_path):
    manager = DatabaseManager(f"sqlite:///{tmp_path / 'loja.db'}")
    manager.init_db()
    session = manager.session_factory()
    yield session
    session.close()
    manager.dispose()


def _save(db, **extra):
    return branding.update_institutional_identity(db, store_name="Loja Teste", tagline="Tudo aqui", **extra)


def test_company_data_is_saved_and_keeps_what_was_not_sent(db):
    saved = _save(
        db,
        address="Rua A, 10, Centro, CEP 99999-999",
        postal_code="01310100",
        business_hours={"mon_fri": "08:30-18:00", "sunday": "Fechado", "delivery_days": "5"},
    )
    assert saved["address"] == "Rua A, 10, Centro, CEP 01310-100"
    assert (saved["address_line"], saved["postal_code"]) == ("Rua A, 10, Centro", "01310-100")
    assert saved["business_hours"]["mon_fri"] == "08h30 às 18h"
    assert saved["business_hours"]["saturday"] == "09h às 14h"
    assert saved["business_hours"]["delivery_days"] == "5"

    again = _save(db)
    assert again["address"] == saved["address"]
    assert again["business_hours"] == saved["business_hours"]


@pytest.mark.parametrize(
    "extra",
    [
        {"postal_code": "123"},
        {"business_hours": {"mon_fri": "19:00-09:00"}},
        {"business_hours": {"mon_fri": "o dia todo"}},
        {"business_hours": {"delivery_days": "0"}},
    ],
)
def test_invalid_company_data_is_refused(db, extra):
    with pytest.raises(DomainValidationError):
        _save(db, **extra)


def test_ai_clock_and_visits_follow_configured_hours():
    hours = {"mon_fri": "10h às 16h", "saturday": "Fechado", "sunday": "10h às 12h"}
    wednesday_17h = datetime(2026, 12, 23, 17, 0, tzinfo=BRASILIA_TZ)
    assert "loja aberta agora" in format_brasilia_clock_context(wednesday_17h)
    closed = format_brasilia_clock_context(wednesday_17h, hours=hours)
    assert "loja fechada" in closed and "segunda a sexta 10h às 16h" in closed

    assert validate_store_visit_schedule_brasilia("domingo às 11h", hours=hours)[0] is True
    ok, reason = validate_store_visit_schedule_brasilia("sábado às 10h", hours=hours)
    assert ok is False and "não abre aos sábados" in reason
    assert validate_store_visit_schedule_brasilia("sexta às 18h", hours=hours)[0] is False
    for text, accepted in (("sexta às 3h da tarde", True), ("sexta 15h30", True), ("sexta 16:30", False)):
        assert validate_store_visit_schedule_brasilia(text, hours=hours)[0] is accepted, text
    assert format_opening_hours("9h às 19h") == "09h às 19h"
