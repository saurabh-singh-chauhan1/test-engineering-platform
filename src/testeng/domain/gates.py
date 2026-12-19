"""Acceptance gates that decide which passing tests are worth keeping.

"Adds value" and "Not redundant" are decided together, as a greedy set cover:
every candidate test contributes *items*: lines and branches it covers that nothing covered before, and surviving
mutants it kills. Tests are taken in order of how many new items they add; a test whose items are all already
covered (by the existing suite, by tests accepted earlier, or by a better test in this batch) adds nothing and is
rejected as redundant. This replaces fuzzy text similarity with a measurable definition of "duplicate".
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Item prefixes. Mutant kills are worth more than a line: a killed mutant is direct proof the test catches bugs.
LINE, BRANCH, MUTANT, ROUTE = "L", "B", "M", "R"   # ROUTE: an app route an E2E test exercises ("POST /tasks")
WEIGHTS = {LINE: 1.0, BRANCH: 1.0, MUTANT: 2.0, ROUTE: 1.0}


def line_item(file: str, line: int) -> str:
    return f"{LINE}|{file}|{line}"


def branch_item(file: str, src: int, dst: int) -> str:
    return f"{BRANCH}|{file}|{src}>{dst}"


def mutant_item(mutant_id: str) -> str:
    return f"{MUTANT}|{mutant_id}"


def _weight(items: set[str]) -> float:
    return sum(WEIGHTS[i.split("|", 1)[0]] for i in items)


@dataclass
class Selection:
    accepted: dict[str, set[str]] = field(default_factory=dict)   # unit -> new items it contributes
    redundant: list[str] = field(default_factory=list)


def select_units(candidates: dict[str, set[str]], already: set[str]) -> Selection:
    """Greedy weighted set cover over the candidates' items, starting from what is `already` covered."""
    covered = set(already)
    remaining = {u: items - covered for u, items in candidates.items()}
    sel = Selection()
    while remaining:
        unit = max(sorted(remaining), key=lambda u: _weight(remaining[u]))
        gain = remaining.pop(unit)
        if not gain:
            sel.redundant.extend(sorted([unit, *remaining]))
            break
        sel.accepted[unit] = gain
        covered |= gain
        remaining = {u: items - covered for u, items in remaining.items()}
    return sel


def count_kind(items: set[str], kind: str) -> int:
    return sum(1 for i in items if i.startswith(kind + "|"))


def flaky_units(outcomes: list[dict[str, str]]) -> dict[str, list[str]]:
    """Units whose outcome differed between repeated runs, with the outcomes seen in each run."""
    seen: dict[str, list[str]] = {}
    for run in outcomes:
        for unit, outcome in run.items():
            seen.setdefault(unit, []).append(outcome)
    return {u: o for u, o in seen.items() if len(set(o)) > 1 or len(o) < len(outcomes)}
