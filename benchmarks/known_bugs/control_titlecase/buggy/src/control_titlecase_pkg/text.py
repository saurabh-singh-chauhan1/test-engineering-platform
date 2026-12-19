"""control_titlecase benchmark module."""

from __future__ import annotations

def title_case(text: str) -> str:
    """Capitalize the first letter of every word and lower-case the rest; words are split on single spaces."""
    return " ".join(w[:1].upper() + w[1:].lower() for w in text.split(" "))
