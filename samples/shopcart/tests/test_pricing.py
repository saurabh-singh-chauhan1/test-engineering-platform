from decimal import Decimal

import pytest

from shopcart.pricing import apply_discount, round_money


def test_round_money_half_up():
    assert round_money("2.345") == Decimal("2.35")


def test_apply_discount_basic():
    assert apply_discount(Decimal("200"), 10) == Decimal("180.00")


def test_apply_discount_rejects_negative():
    with pytest.raises(ValueError):
        apply_discount(Decimal("10"), -1)
