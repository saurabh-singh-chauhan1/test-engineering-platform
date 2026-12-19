"""Builds benchmarks/known_bugs/: small repos, each with a `buggy/` and a `fixed/` version of one function.

Every bug contradicts the function's own docstring, as real bugs do, so a test written from the spec can expose it.
The `control_*` case has no bug (buggy == fixed): any bug it reports is a false report.
Run: uv run python benchmarks/build_known_bugs.py
"""

from __future__ import annotations

import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "known_bugs"

CASES = {
    "leap_year": ("dates", "is_leap_year", '''def is_leap_year(year: int) -> bool:
    """Gregorian leap year: divisible by 4, except century years, which must be divisible by 400."""
    if year % 100 == 0:
        return {FIX}
    return year % 4 == 0
''', "year % 400 == 0", "False", "century years are never leap years (2000 wrongly rejected)"),
    "median": ("stats", "median", '''def median(values: list[float]) -> float:
    """Middle value of the sorted values; for an even count, the mean of the two middle values.
    An empty list raises ValueError."""
    if not values:
        raise ValueError("median of an empty list")
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2:
        return s[mid]
    return {FIX}
''', "(s[mid - 1] + s[mid]) / 2", "s[mid]", "even-length lists return the upper middle value"),
    "chunked": ("batching", "chunked", '''def chunked(items: list, size: int) -> list[list]:
    """Split items into consecutive lists of `size`; the last list may be shorter. size < 1 raises ValueError."""
    if size < 1:
        raise ValueError("size must be at least 1")
    return [items[i:i + size] for i in range(0, {FIX}, size)]
''', "len(items)", "len(items) - len(items) % size", "the last, shorter chunk is dropped"),
    "duration": ("timefmt", "parse_duration", '''import re


def parse_duration(text: str) -> int:
    """Seconds in a duration like "1h30m" or "45s": h = hours, m = minutes, s = seconds. Invalid text raises
    ValueError."""
    m = re.fullmatch(r"(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?", text.strip())
    if not m or not any(m.groups()):
        raise ValueError(f"not a duration: {text!r}")
    h, mins, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mins * {FIX} + s
''', "60", "3600", "minutes are counted as hours"),
    "percent_change": ("finance", "percent_change", '''def percent_change(old: float, new: float) -> float:
    """Change from old to new in percent, rounded to 2 decimals. Raises ValueError when old is 0."""
    if old == 0:
        {FIX}
    return round((new - old) / abs(old) * 100, 2)
''', 'raise ValueError("old value is 0")', "return 0.0", "returns 0.0 instead of raising for old == 0"),
    "clamp": ("bounds", "clamp", '''def clamp(x: float, lo: float, hi: float) -> float:
    """lo if x is below lo, hi if x is above hi, otherwise x. lo > hi raises ValueError."""
    if lo > hi:
        raise ValueError("lo must not exceed hi")
    if x < lo:
        return lo
    if x > hi:
        return {FIX}
    return x
''', "hi", "lo", "values above hi are clamped to lo"),
    "control_titlecase": ("text", "title_case", '''def title_case(text: str) -> str:
    """Capitalize the first letter of every word and lower-case the rest; words are split on single spaces."""
    return " ".join(w[:1].upper() + w[1:].lower() for w in text.split(" "))
''', None, None, "no bug: any bug report here is a false report"),
}


def main() -> None:
    if ROOT.exists():
        shutil.rmtree(ROOT)
    for case, (module, func, template, fixed, buggy, note) in CASES.items():
        for variant, code in (("fixed", fixed), ("buggy", buggy)):
            body = template if code is None else template.replace("{FIX}", code)
            repo = ROOT / case / variant
            (repo / "src" / f"{case}_pkg").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "pyproject.toml").write_text(
                f'[project]\nname = "{case}-pkg"\nversion = "0.1.0"\n\n[tool.pytest.ini_options]\n'
                'testpaths = ["tests"]\npythonpath = ["src"]\n', encoding="utf-8")
            (repo / "src" / f"{case}_pkg" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "src" / f"{case}_pkg" / f"{module}.py").write_text(
                f'"""{case} benchmark module."""\n\nfrom __future__ import annotations\n\n' + body, encoding="utf-8")
            (repo / "tests" / "test_import.py").write_text(
                f"from {case}_pkg import {module}\n\n\ndef test_module_imports():\n"
                f"    assert hasattr({module}, \"{func}\")\n", encoding="utf-8")
        (ROOT / case / "case.toml").write_text(
            f'target = "{func}"\nkind = "{"control" if fixed is None else "bug"}"\ndescription = "{note}"\n',
            encoding="utf-8")
    print(f"built {len(CASES)} cases in {ROOT}")


if __name__ == "__main__":
    main()
