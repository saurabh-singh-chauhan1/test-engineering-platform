"""Self-healing locators: when a UI change breaks a test's locator, propose a verified replacement for approval.

For each test failing on a locator timeout, the Healer reads the locator Playwright was waiting for
(`get_by_role("button", name="Add task")`), takes the accessibility tree saved at the moment of failure, and picks the
element with the same role (or a form field, for `get_by_label`) whose accessible name is most similar. The fix is
applied to a scratch copy and the test re-run; only fixes that make the test get further are proposed, and only a
person applies them (`testeng heal --apply`). Assertions are never touched: a failing `expect(...)` on content is a
behaviour change for a human to judge, not a locator to heal.
"""

from __future__ import annotations

import difflib
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .runner import E2ERunner

_WAITING = re.compile(r'waiting for (?:get_by_role\("(?P<role>[^"]+)", name="(?P<rname>[^"]+)"[^)]*\)|'
                      r'get_by_(?P<kind>label|text|placeholder|title)\("(?P<name>[^"]+)"[^)]*\))')
_ARIA = re.compile(r'^\s*-\s+(?P<role>[a-z]+)\s+"(?P<name>[^"]+)"', re.M)
FIELD_ROLES = {"textbox", "searchbox", "combobox", "spinbutton", "checkbox", "radio", "slider", "switch"}


@dataclass
class Proposal:
    file: str
    test: str
    kind: str          # role:<role> | label | text | ...
    old: str
    new: str
    page: str
    score: float
    verified: bool = False


@dataclass
class HealReport:
    proposals: list[Proposal] = field(default_factory=list)
    still_failing: dict[str, str] = field(default_factory=dict)
    patch: str = ""
    healed_dir: Path | None = None


def broken_locator(text: str) -> tuple[str, str] | None:
    """(kind, name) of the locator a timed-out Playwright action was waiting for."""
    m = _WAITING.search(text)
    if not m:
        return None
    if m.group("role"):
        return f"role:{m.group('role')}", m.group("rname")
    return m.group("kind"), m.group("name")


def candidates(aria: str) -> list[tuple[str, str]]:
    return [(m.group("role"), m.group("name")) for m in _ARIA.finditer(aria)]


def _similarity(a: str, b: str) -> float:
    ta, tb = set(re.findall(r"\w+", a.lower())), set(re.findall(r"\w+", b.lower()))
    jaccard = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    return 0.6 * difflib.SequenceMatcher(None, a.lower(), b.lower()).ratio() + 0.4 * jaccard


def best_match(kind: str, name: str, aria: str, min_score: float = 0.45) -> tuple[str, float] | None:
    if kind.startswith("role:"):
        pool = [n for r, n in candidates(aria) if r == kind[5:]]
    elif kind == "label":
        pool = [n for r, n in candidates(aria) if r in FIELD_ROLES]
    else:
        pool = [n for _r, n in candidates(aria)]
    scored = sorted(((_similarity(name, n), n) for n in set(pool) if n != name), reverse=True)
    if not scored or scored[0][0] < min_score:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.05:
        return None  # ambiguous: leave it to a person
    return scored[0][1], round(scored[0][0], 2)


def _replace_in_locators(source: str, old: str, new: str) -> str:
    """Swap the name only inside get_by_*(...) calls, never in assertions or other strings."""
    pattern = re.compile(r"(get_by_\w+\([^)]*?)([\"'])" + re.escape(old) + r"\2")
    return pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}{new}{m.group(2)}", source)


def heal(test_dir: Path, base_url: str, *, reset_url: str | None = None, max_rounds: int = 6) -> HealReport:
    work = Path(tempfile.mkdtemp(prefix="testeng-heal-"))
    for f in test_dir.glob("test_*.py"):
        shutil.copyfile(f, work / f.name)
    runner = E2ERunner(work, base_url, reset_url=reset_url)
    report = HealReport(healed_dir=work)
    for _ in range(max_rounds):
        run = runner.run()
        failed = [r for r in run.results if r.outcome in ("failed", "error") and "::" in r.nodeid]
        if not failed:
            break
        progress = False
        for r in failed:
            loc = broken_locator(f"{r.message}\n{r.details}")
            page = run.failures.get(r.nodeid, {})
            if loc is None:
                report.still_failing[r.nodeid] = r.message[:200]
                continue
            kind, name = loc
            match = best_match(kind, name, page.get("aria", ""))
            if match is None:
                report.still_failing[r.nodeid] = f"no confident replacement for {kind} {name!r}"
                continue
            new, score = match
            path = work / r.nodeid.split("::")[0]
            before = path.read_text(encoding="utf-8")
            after = _replace_in_locators(before, name, new)
            if after == before:
                report.still_failing[r.nodeid] = f"locator {name!r} not found in the test source"
                continue
            path.write_text(after, encoding="utf-8")
            report.proposals.append(Proposal(path.name, r.unit, kind, name, new, page.get("url", ""), score))
            report.still_failing.pop(r.nodeid, None)
            progress = True
        if not progress:
            break
    final = runner.run()
    passing = {r.unit for r in final.results if r.outcome == "passed"}
    for p in report.proposals:
        p.verified = p.test in passing
    for r in final.results:
        if r.outcome in ("failed", "error") and "::" in r.nodeid:
            report.still_failing.setdefault(r.nodeid, r.message[:200])
        else:
            report.still_failing.pop(r.nodeid, None)
    diffs = []
    for f in sorted(test_dir.glob("test_*.py")):
        a, b = f.read_text(encoding="utf-8"), (work / f.name).read_text(encoding="utf-8")
        if a != b:
            diffs += difflib.unified_diff(a.splitlines(keepends=True), b.splitlines(keepends=True),
                                          f"a/{f.name}", f"b/{f.name}")
    report.patch = "".join(diffs)
    return report


def apply(report: HealReport, test_dir: Path) -> list[Path]:
    """Copy the healed files back (a person decided to accept the proposals)."""
    written = []
    files = {p.file for p in report.proposals if p.verified}
    for name in sorted(files):
        shutil.copyfile(report.healed_dir / name, test_dir / name)  # type: ignore[operator]
        written.append(test_dir / name)
    return written
