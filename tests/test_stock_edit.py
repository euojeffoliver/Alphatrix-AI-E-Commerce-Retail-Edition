"""Editar um produto no painel nunca apaga vendas nem reservas feitas com a tela aberta."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, update

from app.database.models import AuditLog, Inventory
from tests.seed_fixtures import login_admin_with_2fa
from tests.test_cart_survives_payment import Store, store  # noqa: F401

URL = "/api/v1/admin/website/products/1"


def _stock(shop: Store, *, total: int | None = None, reserved: int | None = None) -> tuple[int, int]:
    """Define (se informado) e devolve o estoque total e o reservado do produto 1."""
    values = {"quantity_available": total, "quantity_reserved": reserved}
    values = {k: v for k, v in values.items() if v is not None}
    with shop.db() as db:
        if values:
            db.execute(update(Inventory).where(Inventory.product_id == 1).values(**values))
            db.commit()
        row = db.scalar(select(Inventory).where(Inventory.product_id == 1))
        return row.quantity_available, row.quantity_reserved


def _sell(shop: Store, quantity: int) -> None:
    with shop.db() as db:
        db.execute(
            update(Inventory)
            .where(Inventory.product_id == 1)
            .values(quantity_available=Inventory.quantity_available - quantity)
        )
        db.commit()


@pytest.fixture
def admin(store: Store) -> Store:  # noqa: F811
    login_admin_with_2fa(store.client)
    _stock(store, total=10, reserved=0)
    return store


def test_editing_only_the_text_keeps_the_sales(admin: Store) -> None:
    _sell(admin, 3)
    assert admin.client.put(URL, json={"description": "Texto novo"}).status_code == 200
    assert _stock(admin) == (7, 0)


def test_new_units_are_added_to_what_is_left(admin: Store) -> None:
    _sell(admin, 3)
    response = admin.client.put(URL, json={"stock_change": 5})
    assert response.status_code == 200, response.text
    assert response.json()["inventory"]["sellable_quantity"] == 12
    with admin.db() as db:
        log = db.scalars(select(AuditLog).where(AuditLog.action == "product.updated").order_by(AuditLog.id.desc())).first()
        assert (log.after_json["stock"], log.after_json["stock_change"]) == (12, 5)


def test_reserved_units_stay_reserved(admin: Store) -> None:
    _stock(admin, reserved=4)
    # A tela mostra 6 para vender; salvar 6 nao pode tirar as 4 reservadas
    response = admin.client.put(URL, json={"quantity_available": 6})
    assert response.json()["inventory"]["sellable_quantity"] == 6
    assert _stock(admin) == (10, 4)
    assert admin.client.put(URL, json={"stock_change": -6}).status_code == 200
    assert _stock(admin) == (4, 4)


def test_removing_more_than_is_left_is_refused_with_the_current_number(admin: Store) -> None:
    _sell(admin, 8)
    response = admin.client.put(URL, json={"stock_change": -5, "name": "Nome que nao deve ficar"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert "Agora há 2 unidade(s)" in error["message"] and error["details"]["sellable_quantity"] == 2
    assert _stock(admin) == (2, 0)
    assert admin.client.get(URL).json()["name"] != "Nome que nao deve ficar"


def test_wrong_stock_requests(admin: Store) -> None:
    assert admin.client.put(URL, json={"stock_change": 1, "quantity_available": 5}).status_code == 422
    assert admin.client.put(URL, json={"stock_change": 1_000_000}).status_code == 422
    assert admin.client.put(URL, json={"stock_change": 10**20}).status_code == 422
    assert _stock(admin) == (10, 0)


def test_variants_keep_the_reserved_units(admin: Store) -> None:
    _stock(admin, reserved=2)
    variants = [{"sku": "V-1", "title": "Azul", "stock_available": 3}, {"sku": "V-2", "title": "Preto", "stock_available": 4}]
    assert admin.client.put(URL, json={"variants": variants}).status_code == 200
    assert _stock(admin) == (9, 2)


def test_edits_at_the_same_moment_all_count(admin: Store) -> None:
    barrier = Barrier(4)

    def edit(change: int) -> int:
        client = TestClient(admin.client.app)
        client.cookies.update(admin.client.cookies)
        barrier.wait()
        return client.put(URL, json={"stock_change": change}).status_code

    with ThreadPoolExecutor(4) as pool:
        codes = list(pool.map(edit, (5, 5, -3, -2)))
    applied = sum(change for change, code in zip((5, 5, -3, -2), codes, strict=True) if code == 200)
    assert codes == [200] * 4
    assert _stock(admin) == (10 + applied, 0)
