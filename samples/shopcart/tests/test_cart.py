from decimal import Decimal

from shopcart.cart import Cart


def test_add_item_merges_quantities():
    cart = Cart()
    cart.add_item("mug", "100", 1)
    cart.add_item("mug", "100", 2)
    assert cart.lines["mug"] == (Decimal("100"), 3)
