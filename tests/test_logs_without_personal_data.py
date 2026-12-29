"""Logs sem dados pessoais e scripts do painel no lugar."""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.agents.ai_security import sanitize_ai_output
from app.logging_config import SensitiveDataFilter, redact_sensitive_text
from app.services import operations_service
from app.services.operations import (
    campaigns,
    common,
    deliveries,
    exchanges,
    handoffs,
    recommendations,
    recruitment,
    reservations,
)
from app.services.staff_notifications import SimulatedStaffWhatsAppAdapter, StaffNotification
from tests.seed_fixtures import login_admin_with_2fa


def test_operations_service_facade_exports_all_domain_modules() -> None:
    """Fachada operations_service preserva compatibilidade total apos divisao por dominio."""
    assert operations_service.recommend_products_logic is recommendations.recommend_products_logic
    assert operations_service.create_reservation_logic is reservations.create_reservation_logic
    assert operations_service.lookup_reservation_logic is reservations.lookup_reservation_logic
    assert operations_service.expire_overdue_reservations is reservations.expire_overdue_reservations
    assert operations_service.schedule_delivery_logic is deliveries.schedule_delivery_logic
    assert operations_service.reschedule_delivery_logic is deliveries.reschedule_delivery_logic
    assert operations_service.cancel_delivery_logic is deliveries.cancel_delivery_logic
    assert operations_service.verify_purchase_for_exchange_logic is exchanges.verify_purchase_for_exchange_logic
    assert operations_service.register_exchange_request_logic is exchanges.register_exchange_request_logic
    assert operations_service.register_candidate_logic is recruitment.register_candidate_logic
    assert operations_service.prepare_campaign_logic is campaigns.prepare_campaign_logic
    assert operations_service.create_human_handoff_logic is handoffs.create_human_handoff_logic
    assert operations_service.acquire_delivery_day_lock is common.acquire_delivery_day_lock


def test_modular_admin_js_assets_are_served_and_wired_in_dashboard(seeded_client: TestClient) -> None:
    """Painel /admin carrega admin.js + todos os modulos de dominio sem quebrar /admin/login."""
    expected_assets = (
        "/static/js/admin.js",
        "/static/js/admin/dashboard.js",
        "/static/js/admin/rag.js",
        "/static/js/admin/operations.js",
        "/static/js/admin/integrations.js",
        "/static/js/admin/catalog.js",
        "/static/js/admin/website.js",
    )
    for asset in expected_assets:
        resp = seeded_client.get(asset)
        assert resp.status_code == 200, f"Asset {asset} falhou com HTTP {resp.status_code}"
        assert len(resp.text.strip()) > 100

    assert login_admin_with_2fa(seeded_client).status_code == 200
    dash_html = seeded_client.get("/admin").text
    for asset in expected_assets:
        assert asset in dash_html, f"Asset {asset} nao referenciado em /admin"


def test_log_redaction_strips_pii_and_secrets_without_corrupting_order_codes() -> None:
    """Logs mascaram e-mail, telefone, CPF, JID WhatsApp e credenciais preservando codigos operacionais."""
    raw = (
        "Erro ao notificar cliente@dominio.com (tel +55 11 98888-7766, "
        "jid 5511988887766@s.whatsapp.net, CPF 123.456.789-00) "
        "no pedido AX-20261222-AABBCC e reserva RES-20261222-112233 "
        "usando redis://:SuperSecretPass@redis:6379/0 e Bearer tok_abc123"
    )
    cleaned = redact_sensitive_text(raw)
    assert "cliente@dominio.com" not in cleaned
    assert "98888-7766" not in cleaned
    assert "5511988887766@s.whatsapp.net" not in cleaned
    assert "123.456.789-00" not in cleaned
    assert "SuperSecretPass" not in cleaned
    assert "tok_abc123" not in cleaned
    assert "AX-20261222-AABBCC" in cleaned
    assert "RES-20261222-112233" in cleaned

    record = logging.LogRecord(
        name="test.pii",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="Falha cliente %s tel %s",
        args=("ana@example.com", "11987654321"),
        exc_info=None,
    )
    assert SensitiveDataFilter().filter(record) is True
    assert "ana@example.com" not in record.getMessage()
    assert "11987654321" not in record.getMessage()


def test_staff_notification_adapter_never_logs_raw_customer_pii(caplog) -> None:
    """SimulatedStaffWhatsAppAdapter registra apenas metadados operacionais sem vazar corpo/PII."""
    adapter = SimulatedStaffWhatsAppAdapter()
    notif = StaffNotification(
        department="vendas",
        event_type="sales_reservation",
        reference_code="RES-20261222-999999",
        message="Cliente: Maria Clara\nTelefone: 11977778888\nEmail: maria@exemplo.com",
    )
    with caplog.at_level(logging.INFO, logger="app.services.staff_notifications"):
        adapter.send(notif)

    joined_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "RES-20261222-999999" in joined_logs
    assert "Maria Clara" not in joined_logs
    assert "11977778888" not in joined_logs
    assert "maria@exemplo.com" not in joined_logs


def test_customer_reply_keeps_contacts_but_still_hides_secrets() -> None:
    """Mascara de contato vale para logs; na conversa o cliente precisa ver telefone e e-mail."""
    contacts = "Telefone: 11999990000. Loja: (11) 98888-7777, contato@loja.com.br"
    assert sanitize_ai_output(contacts) == contacts

    cleaned = sanitize_ai_output("token=abc123 5511988887766@s.whatsapp.net CPF 123.456.789-00")
    assert "abc123" not in cleaned
    assert "5511988887766" not in cleaned
    assert "123.456.789-00" not in cleaned


def test_running_migrations_does_not_silence_app_loggers(tmp_path: Path) -> None:
    """fileConfig do Alembic desligava os loggers da aplicacao quando rodava no mesmo processo."""
    app_logger = logging.getLogger("app.services.staff_notifications")
    app_logger.disabled = False
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{tmp_path / 'loggers.db'}")
    command.upgrade(cfg, "0001")
    assert app_logger.disabled is False
