"""A shopping cart with coupons."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .pricing import apply_discount, line_total, round_money, tax_for

COUPONS = {"WELCOME10": ("percent", Decimal("10")), "FLAT50": ("flat", Decimal("50")), "FREESHIP": ("shipping", None)}
SHIPPING_FEE = Decimal("40")
FREE_SHIPPING_FROM = Decimal("500")


@dataclass
class Cart:
    region: str = "IN-KA"
    lines: dict[str, tuple[Decimal, int]] = field(default_factory=dict)
    coupon: str | None = None

    def add_item(self, sku: str, unit_price: Decimal | str, quantity: int = 1) -> None:
        """Add `quantity` units of `sku`. Adding an existing sku increases its quantity (price must match)."""
        if quantity < 1:
            raise ValueError("quantity must be at least 1")
        price = Decimal(str(unit_price))
        if price < 0:
            raise ValueError("price cannot be negative")
        if sku in self.lines:
            old_price, old_qty = self.lines[sku]
            if old_price != price:
                raise ValueError(f"{sku} is already in the cart at {old_price}")
            quantity += old_qty
        self.lines[sku] = (price, quantity)

    def remove_item(self, sku: str, quantity: int | None = None) -> None:
        """Remove `quantity` units of `sku` (all of them when quantity is None). Unknown skus raise KeyError."""
        price, qty = self.lines[sku]
        if quantity is None or quantity >= qty:
            del self.lines[sku]
        else:
            self.lines[sku] = (price, qty - quantity)

    def apply_coupon(self, code: str) -> None:
        """Use one coupon per cart. Codes are case-insensitive; unknown codes raise ValueError."""
        code = code.strip().upper()
        if code not in COUPONS:
            raise ValueError(f"unknown coupon: {code}")
        self.coupon = code

    def subtotal(self) -> Decimal:
        return round_money(sum((line_total(p, q) for p, q in self.lines.values()), Decimal(0)))

    def shipping(self) -> Decimal:
        """Flat fee, free from FREE_SHIPPING_FROM (after discounts) or with the FREESHIP coupon. Empty carts ship free."""
        if not self.lines or self.coupon == "FREESHIP":
            return Decimal(0)
        return Decimal(0) if self._discounted() >= FREE_SHIPPING_FROM else SHIPPING_FEE

    def _discounted(self) -> Decimal:
        subtotal = self.subtotal()
        if self.coupon is None:
            return subtotal
        kind, value = COUPONS[self.coupon]
        if kind == "percent":
            return apply_discount(subtotal, float(value))
        if kind == "flat":
            return max(Decimal(0), subtotal - value)
        return subtotal

    def total(self) -> Decimal:
        """Discounted subtotal + tax on it + shipping (shipping is not taxed)."""
        discounted = self._discounted()
        return round_money(discounted + tax_for(discounted, self.region) + self.shipping())
