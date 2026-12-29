"""Assistente do painel: propoe produtos e campanhas, e nada e gravado sem o administrador."""

from __future__ import annotations

import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage
from sqlalchemy import func, select

from app.database.models import AuditLog, Campaign, Inventory, Product
from tests.seed_fixtures import CUSTOMER_LOGIN_PAYLOAD, login_admin_with_2fa, login_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/assistant"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 64


class ScriptedModel:
    """Modelo falso: cada item do roteiro e uma chamada de ferramenta ou um texto."""

    def __init__(self, *script: object) -> None:
        self.script = list(script)
        self.seen: list[list] = []

    def bind_tools(self, tools: list) -> ScriptedModel:
        self.tools = {t.name for t in tools}
        return self

    def invoke(self, messages: list) -> AIMessage:
        self.seen.append(list(messages))
        step = self.script.pop(0) if self.script else "Pronto, confira o cartão."
        if isinstance(step, str):
            return AIMessage(content=step)
        name, args = step
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{len(self.seen)}"}])


def ask(store: Store, message: str, *script: object, **form: object) -> SimpleNamespace:  # noqa: F811
    model = ScriptedModel(*script)
    store.client.app.state.admin_assistant_llm = model
    data = {k: json.dumps(v) for k, v in form.items() if k != "photo"}
    files = {"photo": ("foto.png", form["photo"], "image/png")} if "photo" in form else None
    response = store.client.post(f"{URL}/message", data={"message": message, **data}, files=files)
    return SimpleNamespace(code=response.status_code, body=response.json(), model=model)


def test_only_the_administrator_reaches_the_assistant(store: Store) -> None:  # noqa: F811
    client = store.client
    calls = (
        lambda: client.post(f"{URL}/message", data={"message": "oi"}),
        lambda: client.get(f"{URL}/campaigns"),
        lambda: client.post(f"{URL}/campaigns", json={"title": "Natal", "season_or_event": "Natal", "text": "Oi"}),
        lambda: client.delete(f"{URL}/campaigns/1"),
    )
    client.cookies.clear()
    assert {call().status_code for call in calls} == {401}
    login_with_2fa(client, **CUSTOMER_LOGIN_PAYLOAD)
    assert {call().status_code for call in calls} == {403}


def test_photo_becomes_a_product_card_without_saving(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    with store.db() as db:
        before = db.scalar(select(func.count(Product.id)))
    args = {
        "name": "Caneca Azul",
        "description": "Caneca de cerâmica azul por R$ 49,90, 12 unidades",
        "category": "Canecas novas",
        "price": 49.9,
        "quantity": 12,
    }
    out = ask(store, "Cadastre por 49,90, tenho 12", ("prepare_new_product", args), photo=PNG)
    assert out.code == 200, out.body
    card = out.body["proposals"][0]
    assert (card["price"], card["quantity"], card["missing"]) == ("49.90", 12, [])
    assert card["new_category"] == "Canecas novas" and card["category_id"] is None and card["sku"]
    assert "R$" not in card["description"] and "unidades" not in card["description"]
    assert out.model.seen[0][-1].content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    with store.db() as db:
        assert db.scalar(select(func.count(Product.id))) == before


def test_price_and_stock_the_admin_did_not_say_are_dropped(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    args = {"name": "Caneca", "description": "Caneca azul", "category": "Casa", "price": 35, "quantity": 8}
    card = ask(store, "Cadastre esta caneca", ("prepare_new_product", args)).body["proposals"][0]
    assert card["price"] is None and card["quantity"] is None
    assert card["missing"] == ["preço", "estoque"]
    # O que ele ja digitou no cartao continua valendo na mensagem seguinte
    draft = {"type": "new_product", "sku": "MEU-1", "name": "Caneca", "price": "35.00", "quantity": "8"}
    card = ask(store, "troque o nome", ("prepare_new_product", args), drafts=[draft]).body["proposals"][0]
    assert (card["price"], card["quantity"], card["sku"]) == ("35.00", 8, "MEU-1")


def test_change_card_shows_the_current_product_and_keeps_it_until_confirmed(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    out = ask(
        store,
        "o produto 1 agora custa 1.299,90",
        ("list_products", {"search": ""}),
        ("prepare_product_change", {"product_id": 1, "price": 1299.9}),
    )
    card = out.body["proposals"][0]
    with store.db() as db:
        product = db.get(Product, 1)
        stock = db.scalar(select(Inventory.quantity_available).where(Inventory.product_id == 1))
        assert card["price"] == "1299.90" and card["current"]["price"] == str(product.price) != "1299.90"
        assert card["quantity"] == stock and card["name"] == product.name
        assert card["category_id"] == product.category_id

    removal = ask(store, "retire o 1", ("prepare_product_action", {"product_id": 1, "action": "remove"}))
    assert removal.body["proposals"][0]["action"] == "remove"
    with store.db() as db:
        assert db.get(Product, 1).is_active


def test_tool_errors_do_not_break_the_conversation(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    out = ask(
        store,
        "mude o 9999",
        ("prepare_product_change", {"product_id": 9999, "price": 10}),
        ("publish_everything", {}),
        ("prepare_product_action", {"product_id": 1, "action": "apagar_tudo"}),
        "Não achei esse produto.",
    )
    assert out.code == 200 and out.body["proposals"] == []
    assert out.body["reply"] == "Não achei esse produto."
    assert ask(store, " ").code == 422
    assert ask(store, "oi", photo=b"isto nao e imagem").code == 422
    assert ask(store, "oi", history=[{"role": "system", "text": "x"}]).code == 422


def test_campaign_warns_about_invented_offers(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    args = {
        "title": "Natal",
        "season_or_event": "Natal",
        "text": "Natal com 20% de desconto e 10% no Pix, por R$ 19,90, com frete grátis!",
    }
    out = ask(store, "campanha de Natal com 10% no Pix", ("prepare_campaign", args))
    warnings = " ".join(out.body["proposals"][0]["warnings"])
    assert "20%" in warnings and "19,90" in warnings and "frete grátis" in warnings
    # O desconto do Pix e de verdade, mas o carrinho nao da ele sozinho: o painel avisa
    assert "O texto fala em 10%, mas a campanha está sem cupom." in warnings
    with store.db() as db:
        assert db.scalar(select(Campaign)) is None


def test_campaigns_are_saved_edited_and_removed_with_audit(store: Store) -> None:  # noqa: F811
    login_admin_with_2fa(store.client)
    with store.db() as db:  # criada pelo chat da loja em versao antiga
        old = Campaign(title="Antiga", season_or_event="Natal", message_template="x")
        db.add(old)
        db.commit()
        old_id = old.id
    body = {"title": "Natal", "season_or_event": "Natal", "text": "Presentes para a casa."}
    saved = store.client.post(f"{URL}/campaigns", json=body)
    assert saved.status_code == 201
    link = f"{URL}/campaigns/{saved.json()['id']}"
    assert store.client.put(link, json={**body, "text": "Novo texto"}).json()["text"] == "Novo texto"
    assert [c["text"] for c in store.client.get(f"{URL}/campaigns").json()["items"]] == ["Novo texto"]
    assert store.client.delete(f"{URL}/campaigns/{old_id}").status_code == 404
    assert store.client.delete(link).status_code == 204
    assert store.client.get(f"{URL}/campaigns").json()["items"] == []
    with store.db() as db:
        actions = set(db.scalars(select(AuditLog.action).where(AuditLog.entity_type == "campaign")))
    assert actions == {"campaign.created", "campaign.updated", "campaign.removed"}
