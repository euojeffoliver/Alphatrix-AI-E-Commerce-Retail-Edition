"""O topo da loja mostra tambem o esgotado, sem tirar o lugar de quem esta a venda."""

from __future__ import annotations

from types import SimpleNamespace

from app.routes.web import _build_hero_slides


def _product(number: int, *, stock: bool = True, featured: bool = False, category: str = "casa") -> SimpleNamespace:
    return SimpleNamespace(
        id=number, category_slug=category, is_featured=featured, inventory=SimpleNamespace(is_in_stock=stock)
    )


def _ids(*products: SimpleNamespace) -> list[int]:
    return [product.id for product in _build_hero_slides(list(products), None)[0]]


def test_the_only_product_appears_even_when_sold_out() -> None:
    assert _ids(_product(1, stock=False)) == [1]


def test_sold_out_comes_after_what_can_be_bought() -> None:
    assert _ids(_product(1, stock=False), _product(2), _product(3)) == [2, 3, 1]


def test_a_full_showcase_keeps_only_available_products() -> None:
    assert _ids(_product(9, stock=False), *[_product(n) for n in range(1, 6)]) == [1, 2, 3, 4]


def test_a_sold_out_product_marked_in_the_panel_goes_first() -> None:
    assert _ids(_product(1), _product(2), _product(3, stock=False, featured=True), _product(4, featured=True))[:2] == [3, 4]
