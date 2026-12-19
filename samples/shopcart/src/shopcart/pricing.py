"""Prices, discounts and tax. All money values are Decimals rounded to cents."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

TAX_RATES = {"IN-KA": Decimal("0.18"), "IN-MH": Decimal("0.18"), "US-CA": Decimal("0.0725"), "US-OR": Decimal("0")}


def round_money(value: Decimal | int | float | str) -> Decimal:
    """Round to cents, halves away from zero (2.345 -> 2.35)."""
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def apply_discount(price: Decimal, percent: float) -> Decimal:
    """Return `price` reduced by `percent` (0-100). Raises ValueError outside that range."""
    if percent < 0 or percent > 100:
        raise ValueError(f"discount must be between 0 and 100, got {percent}")
    return round_money(Decimal(price) * (Decimal(100) - Decimal(str(percent))) / Decimal(100))


def bulk_discount_percent(quantity: int) -> int:
    """Volume discount tier for an order line.

    100 or more units get 15% off, 50 or more get 10%, and 10 or more units get 5%.
    Fewer than 10 units get no discount. Quantities below 1 raise ValueError.
    """
    if quantity < 1:
        raise ValueError("quantity must be at least 1")
    if quantity >= 100:
        return 15
    if quantity >= 50:
        return 10
    if quantity > 10:
        return 5
    return 0


def line_total(unit_price: Decimal, quantity: int) -> Decimal:
    """Price of one order line after the bulk discount."""
    return apply_discount(Decimal(unit_price) * quantity, bulk_discount_percent(quantity))


def tax_for(amount: Decimal, region: str) -> Decimal:
    """Sales tax for `amount` in `region` (for example "US-CA"). Unknown regions raise ValueError."""
    try:
        rate = TAX_RATES[region.upper()]
    except KeyError:
        raise ValueError(f"unknown tax region: {region}") from None
    return round_money(Decimal(amount) * rate)
