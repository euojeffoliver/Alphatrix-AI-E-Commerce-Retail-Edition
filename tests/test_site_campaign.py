"""Campanha no ar: aparece na loja inteira, uma por vez, e sai sozinha no fim do prazo."""

from __future__ import annotations

from datetime import timedelta

from app.services import site_campaign_service as site
from app.timezone_utils import now_brasilia
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, login_admin_with_2fa, login_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/assistant/campaigns"
BAR = "ax-campaign-bar"


def make(store: Store, title: str = "Natal da loja") -> int:  # noqa: F811
    body = {"title": title, "season_or_event": "Natal", "text": "Presentes <b>para</b> a casa."}
    return store.client.post(URL, json=body).json()["id"]


def put(store: Store, campaign_id: int, **changes: object):  # noqa: F811, ANN201
    body = {"active": True, "headline": "Natal com frete combinado", "badge": "Natal", "palette": "natal", **changes}
    return store.client.put(f"{URL}/{campaign_id}/site", json=body)


def test_campaign_shows_on_every_page_and_leaves(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    pages = ("/", "/produto/cafeteira-italiana-3-xicaras", "/carrinho", "/checkout", "/login", "/pagina-que-nao-existe")
    html = {"accept": "text/html"}
    campaign_id = make(store)
    assert BAR not in store.client.get("/").text
    assert put(store, campaign_id).json()["site"]["active"] is True
    for page in pages:
        text = store.client.get(page, headers=html).text
        assert "Natal com frete combinado" in text, page
        assert f"--ax-accent: {site.PALETTES['natal']['accent']};" in text, page
    home = store.client.get("/").text
    assert "ax-flag-campaign" in home
    assert "Presentes &lt;b&gt;para&lt;/b&gt; a casa." in home
    # O painel continua com as cores da loja
    assert site.PALETTES["natal"]["accent"] not in store.client.get("/admin").text
    assert put(store, campaign_id, active=False).json()["site"]["active"] is False
    assert BAR not in store.client.get("/").text


def test_only_one_campaign_is_live_and_removing_it_clears_the_site(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    first, second = make(store), make(store, "Verão")
    put(store, first)
    put(store, second, headline="Verão na loja", palette="site")
    live = {c["id"]: c["site"]["active"] for c in store.client.get(URL).json()["items"]}
    assert live == {first: False, second: True}
    home = store.client.get("/").text
    assert "Verão na loja" in home and "Natal com frete combinado" not in home
    assert store.client.delete(f"{URL}/{second}").status_code == 204
    assert BAR not in store.client.get("/").text


def test_campaign_ends_on_its_last_day(store: Store, monkeypatch) -> None:  # noqa: F811, ANN001
    login_admin_with_2fa(store.client)
    campaign_id = make(store)
    today = now_brasilia()
    assert put(store, campaign_id, ends_on=(today - timedelta(days=1)).date().isoformat()).status_code == 422
    assert put(store, campaign_id, palette="inventada").status_code == 422
    assert put(store, campaign_id, ends_on=today.date().isoformat()).status_code == 200
    with store.db() as db:
        assert site.get_site_campaign(db) is not None
        monkeypatch.setattr(site, "now_brasilia", lambda: today + timedelta(days=1))
        assert site.get_site_campaign(db) is None


def test_only_the_administrator_puts_a_campaign_on_the_site(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    campaign_id = make(store)
    store.client.cookies.clear()
    assert put(store, campaign_id).status_code == 401
    login_with_2fa(store.client, **CUSTOMER_LOGIN_PAYLOAD)
    assert put(store, campaign_id).status_code == 403
