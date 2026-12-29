"""Configuracoes: 2FA na entrada, previa de tema que nao grava nada e aviso unico antes de mudar."""

from __future__ import annotations

from pathlib import Path
import re

from fastapi.testclient import TestClient
import pytest

from app.routes.deps import require_website_stepup_2fa
from tests.seed_fixtures import login_admin_with_2fa, login_customer_with_2fa, unlock_settings

FRONTEND = Path(__file__).resolve().parent.parent / "app" / "frontend"

# Uma rota de cada tela
BEHIND_THE_DOOR = [
    "/api/v1/admin/website/branding",
    "/api/v1/admin/website/chat",
    "/api/v1/admin/integrations/status",
    "/api/v1/admin/integrations/recipients",
    "/api/v1/admin/integrations/whatsapp-cloud",
    "/api/v1/admin/ai",
    "/api/v1/admin/ai/skills",
    "/api/v1/admin/ai/style",
    "/api/v1/admin/ai/improve",
]


def _dependencies(route: object) -> set[object]:
    found, queue = set(), [route.dependant]
    while queue:
        item = queue.pop()
        found.add(item.call)
        queue.extend(item.dependencies)
    return found


@pytest.mark.parametrize("path", BEHIND_THE_DOOR)
def test_settings_need_a_code_even_for_a_logged_admin(seeded_client: TestClient, path: str) -> None:
    login_admin_with_2fa(seeded_client, open_settings=False)
    blocked = seeded_client.get(path)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["details"]["code"] == "WEBSITE_2FA_REQUIRED"

    unlock_settings(seeded_client)
    assert seeded_client.get(path).status_code == 200

    seeded_client.post("/api/v1/admin/website/branding/lock-2fa")
    assert seeded_client.get(path).status_code == 403


def test_no_settings_route_was_left_without_the_door(test_app) -> None:  # type: ignore[no-untyped-def]
    """Rota nova de IA, regra de venda ou WhatsApp oficial tem de nascer atras da porta."""
    prefixes = ("/api/v1/admin/ai", "/api/v1/admin/website/chat", "/api/v1/admin/integrations/whatsapp-cloud", "/api/v1/admin/integrations/wuzapi",
                "/api/v1/admin/integrations/recipients", "/api/v1/admin/store/settings",
                "/api/v1/admin/store/reservation-timeout")
    rules = re.compile(r"/(coupons|shipping-zones|reminders|order-notices|pickup-deadline|human-pause)\b")
    known = [r for part in test_app.routes for r in getattr(getattr(part, "original_router", None), "routes", [part])]
    routes = [r for r in known if hasattr(r, "dependant")
              and (r.path.startswith(prefixes) or (r.path.startswith("/api/v1/admin/") and rules.search(r.path)))]
    assert len(routes) > 40
    open_routes = [r.path for r in routes if require_website_stepup_2fa not in _dependencies(r)]
    assert open_routes == []


def test_daily_work_does_not_ask_for_the_code(seeded_client: TestClient) -> None:
    """Dashboard, pedidos e reposicao continuam abertos para quem ja entrou no painel."""
    login_admin_with_2fa(seeded_client, open_settings=False)
    for path in ("/api/v1/admin/integrations/payments/summary", "/api/v1/admin/orders", "/api/v1/admin/health-overview"):
        assert seeded_client.get(path).status_code == 200, path


def test_an_open_door_is_not_valid_in_another_session(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client)
    stolen = seeded_client.cookies.get("alphatrix_website_2fa")
    other = TestClient(seeded_client.app)
    other.__dict__["_login_step_offsets"] = seeded_client.__dict__["_login_step_offsets"]
    assert login_admin_with_2fa(other, open_settings=False).status_code == 200
    assert other.get("/api/v1/admin/ai", headers={"X-Website-2FA-Token": stolen}).status_code == 403


def test_theme_preview_shows_the_theme_and_changes_nothing(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client)
    themes = seeded_client.get("/api/v1/admin/website/themes").json()["items"]
    before = seeded_client.get("/api/v1/store/config").json()
    theme = next(t for t in themes if t["slug"] != before["active_theme_slug"])
    color = f"--ax-primary: {theme['theme_tokens']['primary_color']}"
    background = f"--ax-hero-bg: {theme['theme_tokens']['hero_bg_color']}"

    page = seeded_client.get("/", params={"previa_tema": theme["slug"]})
    assert color in page.text and background in page.text
    # So o proprio painel pode abrir a previa numa janela
    assert page.headers["x-frame-options"] == "SAMEORIGIN"
    assert "frame-ancestors 'self'" in page.headers["content-security-policy"]

    normal = seeded_client.get("/")
    assert background not in normal.text
    assert normal.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in normal.headers["content-security-policy"]
    assert seeded_client.get("/api/v1/store/config").json() == before


def test_a_customer_cannot_open_the_preview(seeded_client: TestClient) -> None:
    login_customer_with_2fa(seeded_client)
    page = seeded_client.get("/", params={"previa_tema": "obsidian-studio"})
    assert page.status_code == 200
    assert page.headers["x-frame-options"] == "DENY"
    assert page.text == seeded_client.get("/").text


def test_menu_order_and_service_tab_in_customization(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client, open_settings=False)
    html = seeded_client.get("/admin").text
    ids = ["tab-btn-website", "tab-btn-integrations", "tab-btn-sales-rules", "tab-btn-ai", 'data-admin-subtab="settings"']
    positions = [html.index(name) for name in ids]
    assert positions == sorted(positions)
    assert 'id="axt-website-atendimento"' in html
    assert 'id="axt-ia-atendimento"' not in html
    assert html.count('id="confirm-dialog"') == 1


def test_every_settings_tab_has_the_same_lock_button(seeded_client: TestClient) -> None:
    login_admin_with_2fa(seeded_client, open_settings=False)
    html = seeded_client.get("/admin").text
    lock = '<button type="button" class="admin-btn admin-btn-ghost" data-settings-lock>Bloquear</button>'
    for tab in ("website", "integrations", "sales-rules", "ai", "settings"):
        panel = html[html.index(f'id="tab-panel-{tab}"'):]
        assert lock in panel[: panel.index("</section>")], tab
    assert html.count("data-settings-lock") == 5


def test_every_warning_is_the_same() -> None:
    """Nada de janela do navegador, e nenhum formulario de Configuracoes salva sem o aviso."""
    for script in (FRONTEND / "static" / "js").rglob("*.js"):
        assert "window.confirm(" not in script.read_text(), script.name
    admin = FRONTEND / "templates" / "admin"
    names = ("_sales_rules", "_ai", "_whatsapp_cloud", "_website", "_integrations")
    sources = [(admin / f"{name}.html").read_text() for name in names]
    # Os dois botoes da conta simulada carregam o proprio aviso
    forms = [tag for text in sources for tag in re.findall(r"<form [^>]*>", text) if 'id="mp-sim-form"' not in tag]
    assert len(forms) > 15
    assert [tag for tag in forms if "data-confirm=" not in tag] == []
