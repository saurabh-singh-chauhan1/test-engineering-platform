"""Small parsing helpers for order text."""

from __future__ import annotations

import re

_QTY = re.compile(r"^\s*(\d+)\s*[xX*]\s*(.+?)\s*$")


def slugify(text: str, max_length: int = 40) -> str:
    """Lower-case, ASCII letters/digits joined by single dashes, trimmed to max_length without a trailing dash."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    slug = "-".join(words)[:max_length]
    return slug.rstrip("-")


def parse_quantity(line: str) -> tuple[int, str]:
    """Parse "3 x Blue mug" into (3, "Blue mug"). A line with no count means 1. Zero counts raise ValueError."""
    match = _QTY.match(line)
    if not match:
        name = line.strip()
        if not name:
            raise ValueError("empty order line")
        return 1, name
    count = int(match.group(1))
    if count == 0:
        raise ValueError("quantity must be at least 1")
    return count, match.group(2)
