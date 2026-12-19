"""Test generation for one target, end to end: write -> static gates -> run -> triage -> fix loop -> determinism
-> mutation -> selection. The LangGraph pipeline (graph.py) calls `TargetProcessor.process` once per target.

No test is accepted on the LLM's word. A test survives only if it:
  1. Runs        - parses, imports and executes in the sandbox
  2. Passes      - or its failure is a verified code bug, reported separately
  3. Deterministic - passes TESTENG_DETERMINISM_RUNS times in shuffled orders
  4. Adds value  - covers new lines/branches or kills surviving mutants
  5. Clean       - Ruff-clean, no side effects (static policy + runtime guard), within the time budget
  6. Not redundant - selected by the greedy set cover (a test adding nothing new is dropped)
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from ..adapters.llm.router import LLMRouter
from ..agents.agents import audit_against_spec, classify_failures, fix_tests, write_tests
from ..agents.context import TestContext, build_context
from ..analysis.coverage_data import CoverageReport
from ..analysis.repo import RepoProfile
from ..config import Settings
from ..domain.gates import BRANCH, LINE, MUTANT, count_kind, flaky_units, mutant_item, select_units
from ..domain.models import (
    FailureVerdict,
    GateResult,
    MutantStatus,
    SuspectedBug,
    Target,
    TestCaseResult,
    UnitReport,
    UnitStatus,
    Verdict,
)
from ..domain.mutation import MutationEngine
from ..domain.policy import check_policy
from ..domain.testcode import (
    TestFile,
    append_round,
    count_checks,
    drop_param_rows,
    expectations,
    merge_fix,
    parse_test_file,
    spec_probe_from_test,
    stabilise_hypothesis,
    unit_at_line,
    unit_repro,
)
from ..domain.triage import classify_by_rules, verify_quote
from ..execution.lint import autofix, lint
from ..execution.mutation_runner import MutationRunner
from ..execution.pytest_runner import PytestRun, PytestRunner, unit_of
from ..execution.workspace import Workspace
from ..observability import GATE_REJECTIONS
from ..rag import CodeIndex


@dataclass
class Baseline:
    coverage: CoverageReport
    durations: dict[str, float]     # node id -> seconds
    failing: list[str]              # existing tests that already fail (never used as mutant killers)
    summary: str

    def to_json(self) -> dict:
        return {"coverage": self.coverage.to_json(), "durations": self.durations, "failing": self.failing,
                "summary": self.summary}

    @classmethod
    def from_json(cls, d: dict) -> Baseline:
        return cls(CoverageReport.from_json(d["coverage"]), d["durations"], d["failing"], d["summary"])


@dataclass
class UnitRecord:
    report: UnitReport
    code: str
    items: list[str] = field(default_factory=list)   # what an accepted test adds (lines, branches, mutants)


@dataclass
class TargetOutcome:
    target: str
    test_path: str
    file_code: str = ""
    units: list[UnitRecord] = field(default_factory=list)
    bugs: list[SuspectedBug] = field(default_factory=list)
    mutants_total: int = 0
    mutants_killed_before: int = 0
    mutants_killed_after: int = 0
    equivalent: list[str] = field(default_factory=list)
    survivors: list[str] = field(default_factory=list)     # descriptions of mutants still alive
    mutants: list[dict] = field(default_factory=list)      # id, line, operator, description, before, after
    lines_total: int = 0
    lines_before: int = 0
    lines_after: int = 0
    branches_total: int = 0
    branches_before: int = 0
    branches_after: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> list[UnitRecord]:
        return [u for u in self.units if u.report.status == UnitStatus.ACCEPTED]

    @property
    def gained(self) -> set[str]:
        return {i for u in self.accepted for i in u.items}


@dataclass
class _Round:
    records: list[UnitRecord] = field(default_factory=list)
    bugs: list[SuspectedBug] = field(default_factory=list)
    file_code: str = ""
    gains: set[str] = field(default_factory=set)


def _norm_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower().strip("\"'`. ")


def test_path_for(cfg: Settings, target: Target, kind: str = "unit") -> str:
    """Unit tests in `tests/testeng/`, integration tests in `tests/testeng/integration/`."""
    fn = target.function
    stem = fn.file.rsplit("/", 1)[-1].removesuffix(".py")
    name = re.sub(r"\W+", "_", fn.qualname).strip("_").lower()
    folder = cfg.generated_dir.rstrip("/") + ("/integration" if kind == "integration" else "")
    return f"{folder}/test_{stem}_{name}.py"


def _outcome(asserted: str) -> str:
    """`raises X` stays as it is; a value reads `returns <value>`."""
    text = asserted.strip()
    return text if text.startswith("raises") else f"returns {text}"


class TargetProcessor:
    def __init__(self, *, cfg: Settings, profile: RepoProfile, workspace: Workspace, runner: PytestRunner,
                 router: LLMRouter, baseline: Baseline, spec_docs: str = "", index: CodeIndex | None = None,
                 emit: Callable[[str], None] = lambda _m: None, kind: str = "unit"):
        self.cfg = cfg
        self.profile = profile
        self.ws = workspace
        self.runner = runner
        self.mut = MutationRunner(runner)
        self.router = router
        self.baseline = baseline
        self.spec_docs = spec_docs
        self.index = index
        self.emit = emit
        self.kind = kind  # unit | integration (Phase 9): the writer's instructions, test folder and policy

    # ------------------------------------------------------------------ helpers
    def _sources(self, files: list[str]) -> dict[str, str]:
        out = {}
        for f in files:
            try:
                out[f] = self.ws.read(f)
            except (OSError, UnicodeDecodeError):
                pass
        return out

    def _prepare(self, code: str, test_rel: str) -> str:
        return stabilise_hypothesis(autofix(code, test_rel))

    def _baseline_mutation(self, engine: MutationEngine, target: Target, mutants):
        covering = [t for t in target.covering_tests if t not in self.baseline.failing]
        secs = sum(self.baseline.durations.get(t, 0.1) for t in covering)
        return self.mut.run(engine, mutants, covering, per_unit=False, baseline_s=secs)

    # ------------------------------------------------------------------ main entry
    def process(self, target: Target, already: set[str]) -> TargetOutcome:
        fn = target.function
        test_rel = test_path_for(self.cfg, target, self.kind)
        self.ws.remove(test_rel)  # a resumed run redoes this target from a clean slate
        module_src = self.ws.read(fn.file)
        cov = self.baseline.coverage
        universe = cov.items_in(fn.file, fn.body_lineno, fn.end_lineno)
        out = TargetOutcome(target=target.key, test_path=test_rel)
        out.lines_total, out.lines_before, out.branches_total, out.branches_before = cov.function_stats(
            fn.file, fn.body_lineno, fn.end_lineno)

        engine = MutationEngine(module_src, fn.file, fn.qualname)
        mutants = engine.mutants(self.cfg.max_mutants)
        self.emit(f"{fn.qualname}: {len(mutants)} mutants, checking which the existing tests catch")
        base = self._baseline_mutation(engine, target, mutants)
        killed_before = {mid for mid, o in base.items() if o.status in (MutantStatus.KILLED, MutantStatus.TIMEOUT)}
        survivors = [m for m in mutants if m.id not in killed_before]
        had_tests = any(o.status != MutantStatus.NO_COVERAGE for o in base.values())
        out.mutants_total, out.mutants_killed_before = len(mutants), len(killed_before)

        known = set(already) | {mutant_item(m) for m in killed_before}
        accepted_tf: TestFile | None = None
        equivalent: set[str] = set()
        retrieved = self.index.context_for(fn, known_tests=target.covering_tests) if self.index else None
        if retrieved is not None and retrieved.docs:
            self.spec_docs = "\n\n".join([self.spec_docs, *(c.text for c in retrieved.docs)])
        repo_sources = self._sources(self.profile.source_files)
        test_sources = self._sources(self.profile.test_files)
        for rnd in range(1, self.cfg.max_rounds + 1):
            gaps = universe - known
            live = [m for m in survivors if mutant_item(m.id) not in known and m.id not in equivalent]
            if rnd > 1 and not gaps and not live:
                break
            ctx = build_context(target, module_source=module_src, repo_sources=repo_sources,
                                test_sources=test_sources, test_path=test_rel, uncovered=gaps,
                                mutants=live if (rnd > 1 or had_tests) else [],
                                current_file=accepted_tf.code if accepted_tf else "", retrieved=retrieved,
                                kind=self.kind, services=self.runner.service_env)
            self.emit(f"{fn.qualname}: round {rnd}, writing tests ({len(gaps)} uncovered items, "
                      f"{len(live)} surviving mutants)")
            gen = write_tests(self.router, ctx, tier="bulk")
            equivalent |= set(gen.equivalent_mutants) & {m.id for m in live}
            rd = self._round(ctx, gen.code, accepted_tf, test_rel, engine, live, known)
            out.units.extend(rd.records)
            for bug in rd.bugs:  # one report per bug: same repro, or the same spec statement violated
                if not any(bug.repro_code.strip() == b.repro_code.strip()
                           or (bug.spec_quote and _norm_quote(bug.spec_quote) == _norm_quote(b.spec_quote))
                           for b in out.bugs):
                    out.bugs.append(bug)
            if not rd.gains:
                break
            known |= rd.gains
            accepted_tf = parse_test_file(rd.file_code)

        locking = self._bug_locking(fn.name, out)
        if locking and accepted_tf is not None:
            accepted_tf = self._remove_bug_locking(locking, out, accepted_tf, test_rel, engine, mutants)
        if accepted_tf is not None:
            final = autofix(accepted_tf.code, test_rel)
            self.ws.write(test_rel, final)
            out.file_code = final
        gained = out.gained
        lines_after = {int(i.rsplit("|", 1)[1]) for i in gained if i.startswith(f"{LINE}|{fn.file}|")}
        executed = cov.files.get(fn.file)
        base_lines = {ln for ln in (executed.executed if executed else set()) if fn.body_lineno <= ln <= fn.end_lineno}
        out.lines_after = len(base_lines | {ln for ln in lines_after if fn.body_lineno <= ln <= fn.end_lineno})
        out.branches_after = out.branches_before + count_kind(
            {i for i in gained if i.startswith(f"{BRANCH}|{fn.file}|")
             and fn.body_lineno <= int(i.rsplit("|", 1)[1].split(">")[0]) <= fn.end_lineno}, BRANCH)
        killed_after = killed_before | {i.split("|", 1)[1] for i in gained if i.startswith(MUTANT + "|")}
        out.mutants_killed_after = len(killed_after)
        out.equivalent = sorted(equivalent)
        out.survivors = [m.describe() for m in mutants if m.id not in killed_after and m.id not in equivalent]
        for m in mutants:
            after = "killed" if m.id in killed_after else ("equivalent" if m.id in equivalent else "survived")
            out.mutants.append({"id": m.id, "line": m.lineno, "operator": m.operator, "description": m.describe(),
                                "before": base[m.id].status.value, "after": after})
        return out

    def _bug_locking(self, func: str, out: TargetOutcome) -> dict[str, set[int] | None]:
        """Accepted tests that expect a different result than a bug reproduction for the same literal call.

        The function is deterministic, the reproduction fails and the accepted test passes, so the accepted test
        asserts the buggy result: it would block the fix. Parametrize rows are expanded, so only the offending rows
        are returned (a set of row indices); None means the whole (non-parametrized) test."""
        disputed: dict[str, set[str]] = {}
        for b in out.bugs:
            for _row, call, expected in expectations(b.repro_code, b.unit, func):
                disputed.setdefault(call, set()).add(expected)
        result: dict[str, set[int] | None] = {}
        for rec in out.accepted:
            name = rec.report.name
            for row, call, expected in expectations(rec.code, name, func):
                if call in disputed and expected not in disputed[call]:
                    if row is None:
                        result[name] = None
                    elif result.get(name, set()) is not None:
                        result.setdefault(name, set()).add(row)  # type: ignore[union-attr]
        return result

    def _remove_bug_locking(self, locking: dict[str, set[int] | None], out: TargetOutcome, accepted_tf: TestFile,
                            test_rel: str, engine: MutationEngine, mutants) -> TestFile | None:
        """Drop the offending parametrize rows (mechanically: no model involved) or reject the whole test, then
        re-measure what the edited tests still add, so their reported gains stay true."""
        fn = engine.qualname
        replace: dict[str, str] = {}
        dropped: set[str] = set()
        for rec in out.units:
            name = rec.report.name
            if name not in locking or rec.report.status != UnitStatus.ACCEPTED:
                continue
            rows = locking[name]
            new_code = drop_param_rows(rec.code, name, rows) if rows else None
            if new_code is None:
                rec.report.status = UnitStatus.REJECTED
                rec.report.reason = "asserts the result a confirmed bug report disputes: it would lock the bug in"
                rec.report.gates.append(GateResult("not bug-locking", False, rec.report.reason))
                rec.items = []
                dropped.add(name)
            else:
                rec.code = replace[name] = new_code
                rec.report.gates.append(GateResult("not bug-locking", True, f"removed {len(rows)} case(s) that "
                                                                            "asserted a reported bug"))
        self.emit(f"{fn}: bug-locking check removed {sum(len(r or ()) for r in locking.values() if r)} case(s) "
                  f"and {len(dropped)} test(s)")
        keep = set(accepted_tf.units) - dropped
        if not keep:
            return None
        accepted_tf = parse_test_file(accepted_tf.render(keep=keep, replace=replace))
        if not replace:
            return accepted_tf
        self.ws.write(test_rel, accepted_tf.code)
        run = self.runner.run([f"{test_rel}::{n}" for n in replace], coverage=True, guard=True, label="relock")
        covered: dict[str, set[str]] = {n: set() for n in replace}
        for ctx_id, its in (run.coverage.per_context.items() if run.coverage else []):
            if ctx_id.startswith(test_rel + "::") and unit_of(ctx_id) in covered:
                covered[unit_of(ctx_id)] |= its
        by_id = {m.id: m for m in mutants}
        for rec in out.units:
            name = rec.report.name
            if name not in replace:
                continue
            if run.by_unit.get(name) != "passed":  # removing cases cannot make a passing test fail; be safe anyway
                rec.report.status, rec.report.reason, rec.items = UnitStatus.REJECTED, "failed after edit", []
                continue
            claimed = [by_id[i.split("|", 1)[1]] for i in rec.items if i.startswith(MUTANT + "|")
                       and i.split("|", 1)[1] in by_id]
            killed = set()
            if claimed:
                res = self.mut.run(engine, claimed, [f"{test_rel}::{name}"], per_unit=True, units={name},
                                   baseline_s=1.0, guard=True)
                killed = {mid for mid, o in res.items() if name in o.killers}
            rec.items = [i for i in rec.items if (i.startswith(MUTANT + "|") and i.split("|", 1)[1] in killed)
                         or (not i.startswith(MUTANT + "|") and i in covered[name])]
            gain = set(rec.items)
            rec.report.new_lines, rec.report.new_branches = count_kind(gain, LINE), count_kind(gain, BRANCH)
            rec.report.killed = sorted(killed)
        return accepted_tf

    # ------------------------------------------------------------------ one writing round
    def _round(self, ctx: TestContext, code: str, accepted_tf: TestFile | None, test_rel: str,
               engine: MutationEngine, live, known: set[str]) -> _Round:
        rd = _Round()
        accepted_names = set(accepted_tf.units) if accepted_tf else set()
        rejected: dict[str, UnitReport] = {}
        unit_code: dict[str, str] = {}
        attempt = 1
        tf: TestFile | None = None
        run: PytestRun | None = None
        passing: list[str] = []

        def compose(candidate: str) -> str:
            try:
                merged, _notes = append_round(accepted_tf, parse_test_file(candidate))
            except SyntaxError:
                return candidate
            return merged

        code = self._prepare(compose(code), test_rel)
        audited = False
        bug_split: set[str] = set()   # multi-case tests already sent to the Fixer to drop their bug case
        while True:
            file_issues: list[str] = []
            unit_issues: dict[str, list[str]] = defaultdict(list)
            new: list[str] = []
            run, passing = None, []  # acceptance only ever uses results of the current version of the file
            try:
                tf = parse_test_file(code)
            except SyntaxError as e:
                tf = None
                file_issues.append(f"SyntaxError on line {e.lineno}: {e.msg}")
            if tf is not None:
                file_issues += tf.problems
                new = [n for n in tf.units if n not in accepted_names and n not in rejected]
                for n in new:
                    unit_code[n] = tf.units[n].code
                if not new and not rejected:
                    if accepted_names and not tf.problems:
                        break  # a later round that adds nothing new: end it, there is nothing to fix
                    file_issues.append("the file contains no top-level test functions")
                for v in check_policy(code, integration=self.kind == "integration"):
                    if v.unit in new:
                        unit_issues[v.unit].append(v.message)
                    elif v.unit == "<module>":
                        file_issues.append(v.message)
                for issue in lint(code, test_rel):
                    owner = unit_at_line(tf, issue.line)
                    if owner in new:
                        unit_issues[owner].append(f"line {issue.line}: {issue.code} {issue.message}")
                    elif owner is None:
                        file_issues.append(f"line {issue.line}: {issue.code} {issue.message}")
                for n in new:
                    if count_checks(tf.units[n].code) == 0:
                        unit_issues[n].append("has no assertions")

            failures: list[TestCaseResult] = []
            verdicts: dict[str, FailureVerdict] = {}
            if not file_issues:
                runnable = [n for n in new if n not in unit_issues]
                self.ws.write(test_rel, code)
                run = self.runner.run([f"{test_rel}::{n}" for n in runnable], coverage=True, guard=True,
                                      label="candidate") if runnable else None
                if run is not None:
                    collect = [r for r in run.results if "::" not in r.nodeid and r.outcome == "error"]
                    if collect or (run.crashed and not run.results):
                        file_issues.append("the test file failed to load:\n" + (
                            collect[0].details if collect else run.summary())[-1500:])
                    else:
                        outcomes = run.by_unit
                        passing = [n for n in runnable if outcomes.get(n) == "passed"]
                        for n in runnable:
                            if outcomes.get(n) == "skipped":
                                rejected[n] = UnitReport(n, UnitStatus.REJECTED, "skips itself", attempts=attempt)
                        failing = [n for n in runnable if outcomes.get(n) in ("failed", "error", None)]
                        first_fail = {}
                        for r in run.results:
                            if r.unit in failing and r.outcome in ("failed", "error") and r.unit not in first_fail:
                                first_fail[r.unit] = r
                        for n in failing:
                            first_fail.setdefault(n, TestCaseResult(f"{test_rel}::{n}", n, "error",
                                                                    message="did not run", details=run.summary()))
                        failures = [first_fail[n] for n in failing]
                        verdicts = self._triage(ctx, tf, failures, test_rel)  # type: ignore[arg-type]
                        for n, v in verdicts.items():
                            if v.verdict == Verdict.CODE_BUG:
                                bug = self._confirm_bug(ctx, tf, n, v, first_fail[n], test_rel)  # type: ignore[arg-type]
                                if bug:
                                    rd.bugs.append(bug)
                                    self.emit(f"{ctx.target.function.qualname}: suspected bug found by {n}")
                                    if self._multi_case(tf.units[n]) and n not in bug_split:  # type: ignore[union-attr]
                                        # keep its other checks: the Fixer drops only the case exposing the bug
                                        bug_split.add(n)
                                        unit_issues[n].append(
                                            f"exposes a bug that is now reported separately (\"{v.spec_quote}\": "
                                            f"expected {v.expected}, got {v.actual}). Remove only the failing case(s); "
                                            "keep every other case and check unchanged.")
                                    else:
                                        rejected[n] = UnitReport(n, UnitStatus.SUSPECTED_BUG, v.reason,
                                                                 attempts=attempt)
                                else:
                                    verdicts[n] = FailureVerdict(n, Verdict.TEST_BUG, "bug claim did not reproduce")
                            elif v.verdict == Verdict.ENVIRONMENT:
                                rejected[n] = UnitReport(n, UnitStatus.REJECTED, f"environment: {v.reason}",
                                                         attempts=attempt)

            to_fix = sorted(set(unit_issues) | {n for n, v in verdicts.items()
                                                if v.verdict in (Verdict.TEST_BUG, Verdict.UNCLEAR)
                                                and n not in rejected})
            if not file_issues and not to_fix and passing and not audited and tf is not None:
                audited = True
                for name, msg in self._spec_audit(ctx, tf, passing, test_rel, rd).items():
                    unit_issues[name].append(msg)
                to_fix = sorted(unit_issues)
                passing = [n for n in passing if n not in unit_issues]
            if not file_issues and not to_fix:
                break
            if attempt >= self.cfg.max_attempts:
                why = "; ".join(file_issues)[:300] if file_issues else ""
                for n in (new if file_issues else to_fix):
                    if n in rejected:
                        continue
                    reason = why or "; ".join(unit_issues.get(n, [])) or (
                        verdicts[n].reason if n in verdicts else "failed")
                    fail = next((f for f in failures if f.unit == n), None)
                    if fail and n not in unit_issues:
                        reason = f"{reason}: {fail.message[:200]}"
                    rejected[n] = UnitReport(n, UnitStatus.REJECTED, f"still failing after {attempt} attempts "
                                                                     f"({reason})", attempts=attempt)
                break
            tier = "hard" if attempt >= self.cfg.hard_after_attempts else "bulk"
            static = list(file_issues) + [f"{n}: {msg}" for n, msgs in unit_issues.items() for msg in msgs]
            self.emit(f"{ctx.target.function.qualname}: fixing {len(to_fix) or 'the file'} "
                      f"(attempt {attempt + 1}, {tier} model)")
            fixed = fix_tests(self.router, ctx, code, [f for f in failures if f.unit in to_fix], static, tier)
            attempt += 1
            try:
                fixed_tf = parse_test_file(self._prepare(fixed.code, test_rel))
            except SyntaxError:
                code = self._prepare(fixed.code, test_rel)  # next loop reports the syntax error
                continue
            if tf is None or file_issues:
                for name in sorted(set(new) - set(fixed_tf.units)):
                    rejected[name] = UnitReport(name, UnitStatus.REJECTED, "dropped by the Fixer while repairing the "
                                                f"file ({'; '.join(file_issues)[:200]})", attempts=attempt)
                code = self._prepare(compose(fixed_tf.code), test_rel)
                continue
            merged, notes = merge_fix(tf, fixed_tf, set(to_fix), may_drop_checks=bug_split)
            for note in notes:
                name, _, why = note.partition(": ")
                if name in to_fix and ("refused" in why or "dropped" in why):
                    detail = "; ".join(unit_issues.get(name, [])) or (verdicts[name].reason if name in verdicts else "")
                    rejected[name] = UnitReport(name, UnitStatus.REJECTED, f"{why} ({detail})" if detail else why,
                                                attempts=attempt)
            code = self._prepare(compose(merged), test_rel)

        for n, rep in rejected.items():
            rd.records.append(UnitRecord(rep, unit_code.get(n, "")))
            GATE_REJECTIONS.labels(rep.status.value if rep.status != UnitStatus.REJECTED else
                                   rep.reason.split(" ")[0].strip(":(")[:24] or "rejected").inc()
        if not passing or tf is None or run is None:
            if accepted_tf is not None:
                self.ws.write(test_rel, accepted_tf.code)
            else:
                self.ws.remove(test_rel)
            return rd
        self._accept(ctx, tf, run, passing, test_rel, engine, live, known, attempt, rd, accepted_names)
        return rd

    @staticmethod
    def _multi_case(unit) -> bool:
        """Parametrized, or more than one check: worth keeping once its bug case is removed."""
        return any("parametrize" in d for d in unit.decorators) or count_checks(unit.code) > 1

    # ------------------------------------------------------------------ spec audit
    def _spec_audit(self, ctx: TestContext, tf: TestFile, passing: list[str], test_rel: str,
                    rd: _Round) -> dict[str, str]:
        """Passing tests that assert what the code does where the documentation says otherwise.

        Each claim must quote the spec verbatim, name a literal call and a literal expected value; a probe test with
        the documented expectation then runs in the sandbox. Only if the probe FAILS (the code really violates its
        spec) is the claim acted on: the probe becomes a bug report, and the test goes back to the Fixer to drop the
        contradicting case. Methods are skipped (a probe would need object setup)."""
        fn = ctx.target.function
        if not self.cfg.spec_audit or not fn.docstring or fn.class_name:
            return {}
        self.emit(f"{fn.qualname}: auditing {len(passing)} passing test(s) against the documentation")
        audit = audit_against_spec(self.router, ctx, "\n\n".join(tf.units[n].code for n in passing), self.spec_docs)
        sources = [fn.docstring, self.ws.read(fn.file), self.spec_docs]
        out: dict[str, str] = {}
        for c in audit.contradictions:
            name = c.test.split("::")[-1].split("[")[0]
            if name not in passing or not verify_quote(c.spec_quote, sources):
                continue
            probe = self._probe(fn.name, c)
            if probe is not None:
                probe_code = f"{ctx.import_line}\n" + ("import pytest\n" if c.raises else "") + f"\n\n{probe}"
            else:  # the call needs the test's own setup (a fixture, a connection): probe with the test itself
                probe_code = spec_probe_from_test(tf, name, fn.name, c.call, c.spec_expected, c.raises)
                if probe_code is None:
                    continue
            probe_rel = test_rel.replace(".py", "_spec_probe.py")
            self.ws.write(probe_rel, probe_code)
            run = self.runner.run([probe_rel], guard=True, label="spec-probe")
            self.ws.remove(probe_rel)
            if run.by_unit.get("test_spec_probe") not in ("failed", "error"):
                continue  # the code does what the spec says: the claim was wrong, the test stays
            failure = next((r.message for r in run.results if r.outcome in ("failed", "error")), "")
            if not any(c.call in b.repro_code for b in rd.bugs):
                rd.bugs.append(SuspectedBug(target=ctx.target.key, unit="test_spec_probe", repro_code=probe_code,
                                            explanation=f"{c.call} {_outcome(c.asserted)}; the documentation "
                                                        f"implies {c.spec_expected}.", spec_quote=c.spec_quote,
                                            expected=c.spec_expected, actual=c.asserted, confidence=0.9,
                                            failure=failure[:500]))
                self.emit(f"{fn.qualname}: suspected bug: {c.call} contradicts \"{c.spec_quote}\"")
            out[name] = (f"asserts {c.call} == {c.asserted}, but the documentation says \"{c.spec_quote}\" and the "
                         f"code really does violate it (reported as a suspected bug). Remove only that case; keep "
                         f"every other check.")
        return out

    @staticmethod
    def _probe(func: str, c) -> str | None:
        """A probe test from literal parts only (never arbitrary model code)."""
        try:
            call = ast.parse(c.call.strip(), mode="eval").body
        except SyntaxError:
            return None
        if not isinstance(call, ast.Call) or ast.unparse(call.func).split(".")[-1] != func:
            return None
        try:
            for a in [*call.args, *(k.value for k in call.keywords)]:
                ast.literal_eval(a)
            if c.raises:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", c.spec_expected.strip()):
                    return None
                body = f"    with pytest.raises({c.spec_expected.strip()}):\n        {ast.unparse(call)}\n"
            else:
                expected = ast.literal_eval(c.spec_expected.strip())
                body = f"    assert {ast.unparse(call)} == {expected!r}\n"
        except (ValueError, SyntaxError):
            return None
        return f"def test_spec_probe():\n{body}"

    # ------------------------------------------------------------------ triage
    def _triage(self, ctx: TestContext, tf: TestFile, failures: list[TestCaseResult],
                test_rel: str) -> dict[str, FailureVerdict]:
        verdicts: dict[str, FailureVerdict] = {}
        ambiguous: list[TestCaseResult] = []
        for f in failures:
            v = classify_by_rules(f, test_file=test_rel, repo_packages=set(self.profile.packages))
            if v:
                verdicts[f.unit] = v
            else:
                ambiguous.append(f)
        if not ambiguous:
            return verdicts
        self.emit(f"{ctx.target.function.qualname}: classifying {len(ambiguous)} ambiguous failure(s)")
        cls = classify_failures(self.router, ctx, {f.unit: tf.units[f.unit].code for f in ambiguous}, ambiguous,
                                self.spec_docs)
        given = {c.test.split("::")[-1].split("[")[0]: c for c in cls.failures}
        fn = ctx.target.function
        sources = [fn.docstring, self.ws.read(fn.file), self.spec_docs]
        for f in ambiguous:
            c = given.get(f.unit)
            if c is None:
                verdicts[f.unit] = FailureVerdict(f.unit, Verdict.UNCLEAR, "not classified", 0.0, source="llm")
                continue
            verdict = Verdict(c.verdict)
            reason = c.reasoning
            if verdict == Verdict.CODE_BUG:
                if not verify_quote(c.spec_quote, sources):
                    verdict, reason = Verdict.TEST_BUG, f"code-bug claim rejected: quote not found in the repo " \
                                                        f"({c.spec_quote[:80]!r})"
                elif c.confidence < self.cfg.bug_min_confidence:
                    verdict, reason = Verdict.TEST_BUG, f"code-bug claim below confidence threshold ({c.confidence})"
            verdicts[f.unit] = FailureVerdict(f.unit, verdict, reason, c.confidence, c.spec_quote, c.expected,
                                              c.actual, source="llm")
        return verdicts

    def _confirm_bug(self, ctx: TestContext, tf: TestFile, unit: str, v: FailureVerdict, failure: TestCaseResult,
                     test_rel: str) -> SuspectedBug | None:
        """A bug report needs a failure that reproduces: run the test alone twice more."""
        for _ in range(2):
            again = self.runner.run([f"{test_rel}::{unit}"], guard=True, label="bugcheck")
            if again.by_unit.get(unit) not in ("failed", "error"):
                return None
        return SuspectedBug(target=ctx.target.key, unit=unit, repro_code=autofix(unit_repro(tf, unit), test_rel),
                            explanation=v.reason,
                            spec_quote=v.spec_quote, expected=v.expected, actual=v.actual, confidence=v.confidence,
                            failure=failure.message[:500])

    # ------------------------------------------------------------------ acceptance gates
    def _accept(self, ctx: TestContext, tf: TestFile, run: PytestRun, passing: list[str], test_rel: str,
                engine: MutationEngine, live, known: set[str], attempts: int, rd: _Round,
                accepted_names: set[str]) -> None:
        name = ctx.target.function.qualname
        durations: dict[str, float] = defaultdict(float)
        for r in run.results:
            durations[r.unit] += r.duration
        gates: dict[str, list[GateResult]] = {n: [GateResult("runs", True), GateResult("passes", True),
                                                  GateResult("clean", True, "ruff + side-effect policy")]
                                              for n in passing}
        rejected: dict[str, str] = {}
        # an integration test also sets up a database: give it more time
        limit = self.cfg.test_timeout_s * (5 if self.kind == "integration" else 1)
        for n in passing:
            if durations[n] > limit:
                rejected[n] = f"too slow ({durations[n]:.1f}s > {limit:g}s)"

        ok = [n for n in passing if n not in rejected]
        runs = max(1, self.cfg.determinism_runs)
        self.emit(f"{name}: {len(ok)} passing test(s), checking determinism ({runs} shuffled runs)")
        outcomes = [{n: o for n, o in run.by_unit.items() if n in ok}]
        for seed in range(1, runs):
            again = self.runner.run([f"{test_rel}::{n}" for n in ok], guard=True, seed=seed, label="determinism")
            outcomes.append({n: o for n, o in again.by_unit.items() if n in ok})
        for n, seen in flaky_units(outcomes).items():
            rejected[n] = f"flaky: outcomes {seen}"
        for n in ok:
            if n not in rejected:
                gates[n].append(GateResult("deterministic", True, f"{runs}/{runs} shuffled runs passed"))
        ok = [n for n in ok if n not in rejected]

        items: dict[str, set[str]] = {n: set() for n in ok}
        if run.coverage is not None:
            for ctx_id, its in run.coverage.per_context.items():
                if ctx_id.startswith(test_rel + "::") and unit_of(ctx_id) in items:
                    items[unit_of(ctx_id)] |= its
        targets = [m for m in live if mutant_item(m.id) not in known]
        if ok and targets:
            self.emit(f"{name}: running {len(targets)} surviving mutants against the new tests")
            matrix = self.mut.run(engine, targets, [f"{test_rel}::{n}" for n in ok], per_unit=True,
                                  baseline_s=sum(durations[n] for n in ok), units=set(ok), guard=True)
            for mid, outcome in matrix.items():
                for killer in outcome.killers:
                    if killer in items:
                        items[killer].add(mutant_item(mid))

        sel = select_units(items, known)
        for n in sel.redundant:
            rejected[n] = "redundant: adds no coverage or mutant kills beyond existing and accepted tests"
        for n, gain in sel.accepted.items():
            new_l, new_b = count_kind(gain, LINE), count_kind(gain, BRANCH)
            killed = sorted(i.split("|", 1)[1] for i in gain if i.startswith(MUTANT + "|"))
            gates[n].append(GateResult("adds value", True, f"+{new_l} lines, +{new_b} branches, "
                                                           f"{len(killed)} mutants killed"))
            gates[n].append(GateResult("not redundant", True, "chosen by set cover"))
            rep = UnitReport(n, UnitStatus.ACCEPTED, "", gates[n], new_l, new_b, killed, attempts)
            rd.records.append(UnitRecord(rep, tf.units[n].code, sorted(gain)))
            rd.gains |= gain
        for n, why in rejected.items():
            failed_gate = "adds value" if why.startswith("redundant") else (
                "deterministic" if why.startswith("flaky") else "clean")
            rep = UnitReport(n, UnitStatus.REJECTED, why, gates[n] + [GateResult(failed_gate, False, why)],
                             attempts=attempts)
            rd.records.append(UnitRecord(rep, tf.units[n].code))
            GATE_REJECTIONS.labels(failed_gate).inc()
        rd.file_code = tf.render(keep=accepted_names | set(sel.accepted))
        self.ws.write(test_rel, rd.file_code)
