"""Evaluation harness (Phase 8): does the platform find real bugs, and does it avoid harmful tests?

Each benchmark case has a `buggy/` repo, a `fixed/` repo and a target function (benchmarks/known_bugs, or cases
converted from BugsInPy with benchmarks/bugsinpy.py). The pipeline runs on the buggy repo; then the results are
checked against ground truth *in code*:

- a suspected bug counts as detected only if its reproducing test FAILS on the buggy version and PASSES on the fixed
  one; a report whose test fails on both (or comes from the no-bug control) is a false report;
- an accepted test that fails on the fixed version is "bug-locking": it asserts the buggy behaviour and would block
  the fix. A good generator keeps this at zero.

Metrics: detection rate, false-report rate, bug-locking rate, acceptance rate, coverage and mutation gains, cloud LLM
calls per accepted test and run time. `gate()` compares a report with a baseline so CI fails on quality regressions.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .adapters.sandbox import LocalSandbox
from .analysis.repo import profile_repo
from .execution.pytest_runner import PytestRunner
from .execution.workspace import Workspace


@dataclass
class CaseResult:
    case: str
    kind: str                        # bug | control
    target: str
    detected: bool = False
    true_reports: int = 0
    false_reports: int = 0
    accepted: int = 0
    rejected: int = 0
    bug_locking: int = 0
    lines_before: int = 0
    lines_after: int = 0
    lines_total: int = 0
    mutants_before: int = 0
    mutants_after: int = 0
    mutants_total: int = 0
    cloud_calls: int = 0
    seconds: float = 0.0
    error: str = ""
    notes: list[str] = field(default_factory=list)


def load_cases(root: Path, only: list[str] | None = None) -> list[Path]:
    cases = sorted(p for p in root.iterdir() if (p / "case.toml").exists())
    return [c for c in cases if not only or c.name in only]


def run_tests_on(repo: Path, files: dict[str, str], sandbox=None) -> dict[str, str]:
    """Run test files against a copy of `repo`; outcome per test function.

    `sandbox`: the one the run used. Scoring a Docker run must also happen in Docker, with the image that holds the
    repo's dependencies: third-party code (BugsInPy) never runs on the host, and a missing dependency must not make
    a correct test look like it fails on the fixed version."""
    sandbox = sandbox or LocalSandbox()
    profile = profile_repo(repo)
    ensure = getattr(sandbox, "ensure_image", None)
    if ensure is not None:
        ensure(profile.dependencies)
    ws = Workspace.create(repo, Path(tempfile.mkdtemp(prefix="testeng-eval-")) / "ws")
    try:
        for rel, code in files.items():
            ws.write(rel, code)
        run = PytestRunner(sandbox, ws, profile).run(list(files), label="eval")
    finally:
        drop = getattr(sandbox, "_drop", None)
        if drop is not None:   # the warm container of this throwaway workspace
            drop(ws.root)
        shutil.rmtree(ws.root.parent, ignore_errors=True)
    return run.by_unit


def evaluate_case(case_dir: Path, make_platform: Callable[[Path], object]) -> CaseResult:
    meta = tomllib.loads((case_dir / "case.toml").read_text(encoding="utf-8"))
    res = CaseResult(case=case_dir.name, kind=meta["kind"], target=meta["target"])
    platform = make_platform(case_dir)
    start = time.monotonic()
    try:
        run_id = platform.start_run(str(case_dir / "buggy"), only=[meta["target"]], trigger="eval")
        platform.execute(run_id)
    except Exception as e:  # noqa: BLE001 - one failing case must not stop the benchmark
        res.error = f"{type(e).__name__}: {e}"
        res.seconds = round(time.monotonic() - start, 1)
        return res
    finally:
        close = getattr(platform, "close", None)
        if close:
            close()
    res.seconds = round(time.monotonic() - start, 1)
    sandbox = getattr(platform, "sandbox", None)
    store = platform.store
    run = store.get_run(run_id)
    res.cloud_calls = (run.get("llm") or {}).get("cloud_calls", 0)
    tests = store.tests(run_id)
    res.accepted = sum(t["status"] == "accepted" for t in tests)
    res.rejected = sum(t["status"] == "rejected" for t in tests)
    for t in store.targets(run_id):
        m = t["metrics"] or {}
        res.lines_before, res.lines_after, res.lines_total = m.get("lines_before", 0), m.get("lines_after", 0), \
            m.get("lines_total", 0)
        res.mutants_before, res.mutants_after, res.mutants_total = m.get("mutants_killed_before", 0), \
            m.get("mutants_killed_after", 0), m.get("mutants_total", 0)
        # bug-locking: accepted tests that FAIL once the bug is fixed. An error (the file does not import, a fixture
        # breaks) says nothing about the assertion, so it is noted, not counted.
        if t["file_code"]:
            outcomes = run_tests_on(case_dir / "fixed", {t["test_path"]: t["file_code"]}, sandbox)
            locking = [u for u, o in outcomes.items() if o == "failed"]
            res.bug_locking += len(locking)
            res.notes += [f"bug-locking test: {u}" for u in locking]
            res.notes += [f"could not run on the fixed version ({o}): {u}" for u, o in outcomes.items()
                          if o not in ("passed", "failed")]
    for b in store.bugs(run_id):
        rel = f"tests/test_repro_{b['unit']}.py"
        on_buggy = run_tests_on(case_dir / "buggy", {rel: b["repro_code"]}, sandbox).get(b["unit"])
        on_fixed = run_tests_on(case_dir / "fixed", {rel: b["repro_code"]}, sandbox).get(b["unit"])
        real = res.kind == "bug" and on_buggy in ("failed", "error") and on_fixed == "passed"
        res.true_reports += real
        res.false_reports += not real
        res.notes.append(f"bug report {b['unit']}: buggy={on_buggy} fixed={on_fixed} -> "
                         f"{'confirmed' if real else 'FALSE report'}")
    res.detected = res.true_reports > 0
    close = getattr(sandbox, "close", None)
    if close is not None:
        close()
    return res


def summarize(results: list[CaseResult]) -> dict:
    bugs = [r for r in results if r.kind == "bug" and not r.error]
    ran = [r for r in results if not r.error]
    reports = sum(r.true_reports + r.false_reports for r in ran)
    accepted = sum(r.accepted for r in ran)
    judged = accepted + sum(r.rejected for r in ran)

    def mean(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 4) if xs else 0.0

    return {
        "cases": len(results), "errors": sum(1 for r in results if r.error),
        "detection_rate": round(sum(r.detected for r in bugs) / len(bugs), 4) if bugs else 0.0,
        "false_report_rate": round(sum(r.false_reports for r in ran) / reports, 4) if reports else 0.0,
        "bug_locking_rate": round(sum(r.bug_locking for r in ran) / accepted, 4) if accepted else 0.0,
        "acceptance_rate": round(accepted / judged, 4) if judged else 0.0,
        "line_coverage_gain": mean([(r.lines_after - r.lines_before) / r.lines_total for r in ran if r.lines_total]),
        "mutation_gain": mean([(r.mutants_after - r.mutants_before) / r.mutants_total for r in ran
                               if r.mutants_total]),
        "cloud_calls_per_accepted_test": round(sum(r.cloud_calls for r in ran) / accepted, 3) if accepted else 0.0,
        "seconds": round(sum(r.seconds for r in results), 1),
    }


# Direction of "better" for each metric, and how much worse than the baseline is tolerated.
GATES = {"detection_rate": (+1, 0.0), "false_report_rate": (-1, 0.0), "bug_locking_rate": (-1, 0.0),
         "acceptance_rate": (+1, 0.10), "line_coverage_gain": (+1, 0.05), "mutation_gain": (+1, 0.05)}


def gate(summary: dict, baseline: dict) -> list[str]:
    """Regressions of `summary` against `baseline` beyond the tolerances (empty list = pass)."""
    problems = []
    for metric, (direction, tolerance) in GATES.items():
        if metric not in baseline:
            continue
        drop = (baseline[metric] - summary.get(metric, 0.0)) * direction
        if drop > tolerance + 1e-9:
            problems.append(f"{metric}: {summary.get(metric, 0.0)} vs baseline {baseline[metric]} "
                            f"(allowed {'drop' if direction > 0 else 'rise'} {tolerance})")
    if summary.get("errors"):
        problems.append(f"{summary['errors']} case(s) errored")
    return problems


def report_markdown(results: list[CaseResult], summary: dict) -> str:
    lines = ["# Evaluation", "", "| Metric | Value |", "|---|---|"]
    lines += [f"| {k.replace('_', ' ')} | {v} |" for k, v in summary.items()]
    lines += ["", "| Case | Kind | Detected | True / false reports | Accepted | Bug-locking | Lines | Mutants | s |",
              "|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r.case} | {r.kind} | {'yes' if r.detected else ('-' if r.kind == 'control' else 'no')} | "
                     f"{r.true_reports} / {r.false_reports} | {r.accepted} | {r.bug_locking} | "
                     f"{r.lines_before}->{r.lines_after} of {r.lines_total} | "
                     f"{r.mutants_before}->{r.mutants_after} of {r.mutants_total} | {r.seconds} |"
                     + (f" error: {r.error[:80]}" if r.error else ""))
    return "\n".join(lines) + "\n"


def save(results: list[CaseResult], summary: dict, path: Path) -> None:
    path.write_text(json.dumps({"summary": summary, "cases": [asdict(r) for r in results]}, indent=1),
                    encoding="utf-8")
