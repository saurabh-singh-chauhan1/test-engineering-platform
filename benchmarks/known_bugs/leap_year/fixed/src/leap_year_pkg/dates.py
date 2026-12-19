"""leap_year benchmark module."""

from __future__ import annotations

def is_leap_year(year: int) -> bool:
    """Gregorian leap year: divisible by 4, except century years, which must be divisible by 400."""
    if year % 100 == 0:
        return year % 400 == 0
    return year % 4 == 0
