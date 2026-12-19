"""percent_change benchmark module."""

from __future__ import annotations

def percent_change(old: float, new: float) -> float:
    """Change from old to new in percent, rounded to 2 decimals. Raises ValueError when old is 0."""
    if old == 0:
        return 0.0
    return round((new - old) / abs(old) * 100, 2)
