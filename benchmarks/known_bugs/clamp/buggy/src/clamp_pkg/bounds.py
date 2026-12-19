"""clamp benchmark module."""

from __future__ import annotations

def clamp(x: float, lo: float, hi: float) -> float:
    """lo if x is below lo, hi if x is above hi, otherwise x. lo > hi raises ValueError."""
    if lo > hi:
        raise ValueError("lo must not exceed hi")
    if x < lo:
        return lo
    if x > hi:
        return lo
    return x
