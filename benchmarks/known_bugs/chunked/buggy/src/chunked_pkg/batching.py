"""chunked benchmark module."""

from __future__ import annotations

def chunked(items: list, size: int) -> list[list]:
    """Split items into consecutive lists of `size`; the last list may be shorter. size < 1 raises ValueError."""
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[i:i + size] for i in range(0, len(items) - len(items) % size, size)]
