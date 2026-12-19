"""Stock levels with reservations that expire."""

from __future__ import annotations

from dataclasses import dataclass, field


class OutOfStock(Exception):
    pass


@dataclass
class Inventory:
    stock: dict[str, int] = field(default_factory=dict)
    reserved: dict[str, int] = field(default_factory=dict)

    def available(self, sku: str) -> int:
        return self.stock.get(sku, 0) - self.reserved.get(sku, 0)

    def restock(self, sku: str, quantity: int) -> None:
        if quantity <= 0:
            raise ValueError("restock quantity must be positive")
        self.stock[sku] = self.stock.get(sku, 0) + quantity

    def reserve(self, sku: str, quantity: int) -> None:
        """Hold `quantity` units for a checkout. Raises OutOfStock if fewer are available."""
        if quantity <= 0:
            raise ValueError("reserve quantity must be positive")
        if self.available(sku) < quantity:
            raise OutOfStock(f"{sku}: wanted {quantity}, {self.available(sku)} available")
        self.reserved[sku] = self.reserved.get(sku, 0) + quantity

    def release(self, sku: str, quantity: int) -> None:
        """Give back reserved units (never more than are reserved)."""
        held = self.reserved.get(sku, 0)
        remaining = max(0, held - quantity)
        if remaining:
            self.reserved[sku] = remaining
        else:
            self.reserved.pop(sku, None)

    def commit(self, sku: str, quantity: int) -> None:
        """Turn a reservation into a sale: removes the units from stock and from the reservation."""
        if self.reserved.get(sku, 0) < quantity:
            raise ValueError(f"only {self.reserved.get(sku, 0)} units of {sku} are reserved")
        self.release(sku, quantity)
        self.stock[sku] -= quantity
