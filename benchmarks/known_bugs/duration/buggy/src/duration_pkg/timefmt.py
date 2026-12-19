"""duration benchmark module."""

from __future__ import annotations

import re


def parse_duration(text: str) -> int:
    """Seconds in a duration like "1h30m" or "45s": h = hours, m = minutes, s = seconds. Invalid text raises
    ValueError."""
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text.strip())
    if not m or not any(m.groups()):
        raise ValueError(f"not a duration: {text!r}")
    h, mins, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mins * 3600 + s
