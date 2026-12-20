"""Flaky Test Detective (Phase 4): find tests whose outcome changes between runs and explain why.

1. Run the whole suite N times, each in a different seeded random order with a different PYTHONHASHSEED.
2. Tests with mixed outcomes are flaky (always-failing tests are reported as broken, not flaky).
3. For each flaky test, experiments decide the cause (`domain.flakiness.classify`):
   run it alone with the failing runs' hash seeds and with the passing runs' seeds, then alone repeatedly.
4. Order-dependent tests get their polluter found by bisection over the tests that ran before them.
5. Static signals in the test and the functions it calls (from the Phase 3 call graph) name intrinsic causes and
   flag at-risk tests that are stable today.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from .domain.flakiness import CAUSE_HELP, RISKY, RootCause, classify, static_signals, summarize
from .execution.pytest_runner import PytestRunner
from .rag import CodeIndex

FAILED = ("failed", "error")


@dataclass
class FlakyFinding:
    test_id: str
    runs: int
    failures: int
    root_cause: RootCause
    evidence: list[str] = field(default_factory=list)
    polluter: str | None = None
    signals: list[str] = field(default_factory=list)
    explanation: str = ""
    fix: str = ""

    @property
    def flake_rate(self) -> float:
        return self.failures / self.runs if self.runs else 0.0


@dataclass
class FlakyReport:
    runs: int
    tests: int
    flaky: list[FlakyFinding] = field(default_factory=list)
    broken: list[str] = field(default_factory=list)
    at_risk: list[tuple[str, list[str]]] = field(default_factory=list)
    all_tests: list[str] = field(default_factory=list)


class FlakyDetective:
    def __init__(self, runner: PytestRunner, index: CodeIndex | None = None, *, isolation_runs: int = 4,
                 emit: Callable[[str], None] = lambda _m: None):
        self.runner = runner
        self.index = index
        self.isolation_runs = isolation_runs
        self.emit = emit

    def _alone(self, test: str, hash_seed: int) -> str:
        run = self.runner.run([test], hash_seed=hash_seed, label="flaky-alone")
        return run.by_unit.get(test.split("::", 1)[1].split("[")[0], "error") if "::" in test else "error"

    def _outcome(self, run, test: str) -> str:
        for r in run.results:
            if r.nodeid == test:
                return r.outcome
        return "error" if run.crashed else "missing"

    def _signals(self, test: str) -> list[RootCause]:
        if self.index is None:
            return []
        file, _, name = test.partition("::")
        key = f"{file}::{name.split('[')[0].replace('::', '.')}"
        texts = [c.text for c in self.index.chunks if f"{c.file}::{c.name}" == key]
        texts += [c.text for c in self.index.graph.callees(key)]
        for callee in list(self.index.graph.calls.get(key, ())):  # one more level: helpers of helpers
            texts += [c.text for c in self.index.graph.callees(callee)]
        return static_signals(texts)

    def find_polluter(self, victim: str, before: list[str], hash_seed: int, max_runs: int = 12) -> str | None:
        """Bisect the tests that ran before `victim` down to the one that makes it fail."""
        def fails_after(prefix: list[str]) -> bool:
            run = self.runner.run([*prefix, victim], hash_seed=hash_seed, label="flaky-bisect")
            return self._outcome(run, victim) in FAILED

        candidates = list(before)
        if not candidates or not fails_after(candidates):
            return None
        runs = 1
        while len(candidates) > 1 and runs < max_runs:
            half = candidates[:len(candidates) // 2]
            runs += 1
            candidates = half if fails_after(half) else candidates[len(candidates) // 2:]
        return candidates[0] if len(candidates) == 1 and fails_after(candidates) else None

    def scan(self, runs: int = 10) -> FlakyReport:
        orders: list[list[str]] = []
        outcomes: list[dict[str, str]] = []
        for seed in range(1, runs + 1):
            run = self.runner.run([], seed=seed, label="flaky")
            orders.append([r.nodeid for r in run.results])
            outcomes.append({r.nodeid: r.outcome for r in run.results if "::" in r.nodeid})
            self.emit(f"run {seed}/{runs}: {run.summary()}")
        stats = summarize(outcomes)
        report = FlakyReport(runs=runs, tests=len(stats), all_tests=sorted(stats))
        for test, (fails, n) in sorted(stats.items()):
            if fails == n:
                report.broken.append(test)
            elif fails:
                report.flaky.append(self._investigate(test, fails, n, orders, outcomes))
        flaky_ids = {f.test_id for f in report.flaky}
        for test, (fails, _n) in sorted(stats.items()):
            if fails == 0 and test not in flaky_ids:
                risky = [s.value for s in self._signals(test) if s in RISKY]
                if risky:
                    report.at_risk.append((test, risky))
        return report

    def _investigate(self, test: str, fails: int, n: int, orders: list[list[str]],
                     outcomes: list[dict[str, str]]) -> FlakyFinding:
        self.emit(f"investigating {test} ({fails}/{n} runs failed)")
        fail_seeds = [i + 1 for i, o in enumerate(outcomes) if o.get(test) in FAILED]
        pass_seeds = [i + 1 for i, o in enumerate(outcomes) if o.get(test) == "passed"]
        alone_fail = [self._alone(test, s) for s in fail_seeds[:3]]
        alone_pass = [self._alone(test, s) for s in pass_seeds[:3]]
        alone_rep = [self._alone(test, fail_seeds[0]) for _ in range(self.isolation_runs)]
        signals = self._signals(test)
        cause = classify(alone_with_fail_seeds=alone_fail, alone_with_pass_seeds=alone_pass,
                         alone_repeated=alone_rep, signals=signals)
        evidence = [f"failed in {fails} of {n} shuffled full-suite runs",
                    f"alone with the failing runs' hash seeds: {', '.join(alone_fail)}",
                    f"alone with the passing runs' hash seeds: {', '.join(alone_pass)}",
                    f"alone {len(alone_rep)}x with one seed: {', '.join(alone_rep)}"]
        if signals:
            evidence.append("code signals: " + ", ".join(s.value for s in signals))
        finding = FlakyFinding(test, n, fails, cause, evidence, signals=[s.value for s in signals])
        if cause == RootCause.ORDER_DEPENDENT:
            idx = fail_seeds[0] - 1
            order = orders[idx]
            before = order[:order.index(test)] if test in order else []
            finding.polluter = self.find_polluter(test, [t for t in before if "::" in t], fail_seeds[0])
            if finding.polluter:
                finding.evidence.append(f"fails right after {finding.polluter} (found by bisection)")
            else:
                intrinsic = [s for s in signals if s != RootCause.HASH_ORDER]
                if intrinsic:  # passed alone by luck: no polluter exists, the code says what is random
                    finding.root_cause = intrinsic[0]
                    finding.evidence.append("no polluter found by bisection; classified from code signals")
        finding.explanation, finding.fix = CAUSE_HELP[finding.root_cause]  # replaced by explain() when asked
        return finding

    def explain(self, finding: FlakyFinding, router) -> None:
        """Optional: one hard-model call per flaky test for a plain-language explanation and a suggested fix."""
        from .agents.agents import explain_flaky

        file, _, name = finding.test_id.partition("::")
        key = f"{file}::{name.split('[')[0].replace('::', '.')}"
        code = []
        if self.index is not None:
            code = [c.text for c in self.index.chunks if f"{c.file}::{c.name}" == key]
            code += [c.text for c in self.index.graph.callees(key)]
            if finding.polluter:
                pf, _, pn = finding.polluter.partition("::")
                code += [c.text for c in self.index.chunks if f"{c.file}::{c.name}" == f"{pf}::{pn.split('[')[0]}"]
        advice = explain_flaky(router, finding.test_id, finding.root_cause.value, finding.evidence, code)
        finding.explanation, finding.fix = advice.explanation, advice.fix
