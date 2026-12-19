"""Mutation Judge, execution part: run each mutant against a chosen set of tests.

Two modes:
- `kill_check` (baseline): does *any* of the existing tests that cover the function notice the mutant? pytest stops
  at the first failure (-x), so killed mutants are cheap.
- `kill_matrix` (candidates): which candidate tests fail on which mutants. Needed per test, because the selection
  gate rewards each test for the mutants *it* kills.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from ..domain.models import Mutant, MutantStatus
from ..domain.mutation import MutationEngine
from .pytest_runner import PytestRunner


@dataclass
class MutantOutcome:
    status: MutantStatus
    killers: set[str] = field(default_factory=set)  # units that failed on this mutant


class MutationRunner:
    def __init__(self, runner: PytestRunner, *, min_timeout: float = 10.0, factor: float = 4.0):
        self.runner = runner
        self.min_timeout = min_timeout
        self.factor = factor

    def _timeout(self, baseline_s: float) -> float:
        return max(self.min_timeout, self.factor * baseline_s + 3.0)

    def run(self, engine: MutationEngine, mutants: list[Mutant], tests: list[str], *, per_unit: bool,
            baseline_s: float, units: set[str] | None = None, guard: bool = False,
            progress: Callable[[int, int], None] | None = None) -> dict[str, MutantOutcome]:
        out: dict[str, MutantOutcome] = {}
        if not tests:
            return {m.id: MutantOutcome(MutantStatus.NO_COVERAGE) for m in mutants}
        timeout = self._timeout(baseline_s)
        for i, m in enumerate(mutants):
            with self.runner.ws.mutated(m.file, engine.apply(m)):
                run = self.runner.run(tests, stop_first=not per_unit, timeout=timeout, guard=guard, label="mutant")
            if run.exec.timed_out:
                out[m.id] = MutantOutcome(MutantStatus.TIMEOUT, set(units or ()))
            else:
                bad = [r for r in run.results if r.outcome in ("failed", "error")]
                failed = {r.unit for r in bad if "::" in r.nodeid}
                if any("::" not in r.nodeid for r in bad) or (not run.results and run.exec.returncode != 0):
                    failed = set(units or {"<collection>"})  # the mutant broke the import: every test fails
                out[m.id] = MutantOutcome(MutantStatus.KILLED if failed else MutantStatus.SURVIVED, failed)
            if progress:
                progress(i + 1, len(mutants))
        return out
