"""median benchmark module."""

from __future__ import annotations

def median(values: list[float]) -> float:
    """Middle value of the sorted values; for an even count, the mean of the two middle values.
    An empty list raises ValueError."""
    if not values:
        raise ValueError("median of an empty list")
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2
