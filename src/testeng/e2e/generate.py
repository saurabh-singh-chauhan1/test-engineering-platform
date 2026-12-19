"""E2E test generation with the same "prove it" discipline as unit tests.

explore -> write (LLM) -> static gates -> run against the live app -> fix loop (with the page's accessibility tree
at the failure) -> determinism (shuffled re-runs, app reset before every test) -> set cover over the app routes
each test exercises -> accepted file + report. Every accepted test uses role/label locators, so the Healer can repair
it after UI changes.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters.llm.router import LLMRouter
from ..agents.agents import DATA_RULE, _fence
from ..agents.schemas import FixedTests, GeneratedTests
from ..domain.gates import ROUTE, flaky_units, select_units
from ..domain.testcode import merge_fix, parse_test_file, unit_at_line
from ..execution.lint import autofix, lint
from .explorer import FlowMap, explore
from .runner import E2ERunner

E2E_WRITER = f"""You write end-to-end tests for a web app with pytest-playwright (sync API).

{DATA_RULE}

Rules:
- Top-level `def test_...(page)` functions only; `from playwright.sync_api import Page, expect`.
- Navigate with relative paths: `page.goto("/tasks")` (the base URL is configured).
- Locate elements ONLY by role, label or text: page.get_by_role("button", name="..."), page.get_by_label("..."),
  page.get_by_text("..."). Never CSS or XPath (`page.locator(...)`), never fixed waits (`wait_for_timeout`, sleep):
  `expect(...)` waits by itself.
- Every test asserts the outcome a user would see with `expect(...)` (URL, heading, text, element state).
- Each test covers ONE user flow end to end (sign in, create, complete, error message...). The app is reset before
  every test, so each test does its own setup (for example signs in first).
- Use the accessible names exactly as they appear in the accessibility trees below.
"""

E2E_FIXER = f"""You fix failing pytest-playwright tests. The failure output and the page's accessibility tree at the
moment of failure are given: use the real roles and accessible names from that tree.

{DATA_RULE}

Change only the failing tests, keep every assertion (never weaken), use only get_by_role / get_by_label / get_by_text
locators and no fixed waits. Return the complete file.
"""


@dataclass
class E2EOutcome:
    out_dir: Path
    flowmap: FlowMap
    accepted: dict[str, list[str]] = field(default_factory=dict)   # test -> routes it adds
    rejected: dict[str, str] = field(default_factory=dict)
    file_code: str = ""


def e2e_issues(code: str) -> tuple[list[str], dict[str, list[str]]]:
    """File-level and per-test problems: CSS/XPath locators, fixed waits, absolute URLs, no assertions."""
    tf = parse_test_file(code)
    unit_issues: dict[str, list[str]] = defaultdict(list)
    file_issues = list(tf.problems)
    for node in ast.walk(ast.parse(code)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = unit_at_line(tf, node.lineno)
        sink = unit_issues[owner] if owner else file_issues
        attr = node.func.attr
        first = node.args[0].value if node.args and isinstance(node.args[0], ast.Constant) else None
        if attr == "locator" and first != "body":
            sink.append(f"line {node.lineno}: uses a CSS/XPath locator; use get_by_role/get_by_label/get_by_text")
        elif attr == "wait_for_timeout" or ast.unparse(node.func) == "time.sleep":
            sink.append(f"line {node.lineno}: fixed wait; rely on expect(), which waits")
        elif attr == "goto" and isinstance(first, str) and first.startswith("http"):
            sink.append(f"line {node.lineno}: absolute URL; use a relative path")
    for name, unit in tf.units.items():
        if "expect(" not in unit.code and "assert " not in unit.code:
            unit_issues[name].append("has no expect(...) assertion")
    return file_issues, {k: v for k, v in unit_issues.items() if v}  # lookups above create empty entries


def generate(router: LLMRouter, base_url: str, out_dir: Path, *, login: tuple[str, str] | None = None,
             reset_url: str | None = None, max_pages: int = 20, max_attempts: int = 3, determinism_runs: int = 3,
             emit: Callable[[str], None] = lambda _m: None, flowmap: FlowMap | None = None) -> E2EOutcome:
    fm = flowmap or explore(base_url, max_pages=max_pages, login=login)
    emit(f"Explored {len(fm.pages)} page(s): {', '.join(p.path for p in fm.pages)}")
    out = E2EOutcome(out_dir=out_dir, flowmap=fm)
    runner = E2ERunner(out_dir, base_url, reset_url=reset_url)
    test_rel = "test_e2e_generated.py"
    creds = (f"\n\nTest account for signing in: username {login[0]!r}, password {login[1]!r}." if login else "")
    gen = router.call("bulk", "e2e_write", system=E2E_WRITER, schema=GeneratedTests,
                      prompt=f"APP MAP:\n{_fence(fm.summary())}{creds}\n\nWrite the test file.")
    code = autofix(gen.code, test_rel)
    passing: list[str] = []
    run = None
    for attempt in range(1, max_attempts + 1):
        try:
            tf = parse_test_file(code)
        except SyntaxError as e:
            file_issues, unit_issues, tf = [f"SyntaxError line {e.lineno}: {e.msg}"], {}, None
        else:
            file_issues, unit_issues = e2e_issues(code)
            for issue in lint(code, test_rel):
                owner = unit_at_line(tf, issue.line)
                (unit_issues.setdefault(owner, []) if owner else file_issues).append(
                    f"line {issue.line}: {issue.code} {issue.message}")
        failures, failed_units = [], set(unit_issues)
        passing, run = [], None
        if tf is not None and not file_issues:
            (out_dir / test_rel).write_text(code, encoding="utf-8")
            runnable = [n for n in tf.units if n not in out.rejected and n not in unit_issues]
            if runnable:
                run = runner.run([f"{test_rel}::{n}" for n in runnable])
                outcomes = run.by_unit
                passing = [n for n in runnable if outcomes.get(n) == "passed"]
                for r in run.results:
                    if r.outcome in ("failed", "error") and "::" in r.nodeid and r.unit in runnable:
                        page = run.failures.get(r.nodeid, {})
                        failures.append(f"### {r.unit}\n{r.message}\n{r.details[-1500:]}\nPAGE {page.get('url', '')}"
                                        f" ACCESSIBILITY TREE AT FAILURE:\n{page.get('aria', '')[:1500]}")
                        failed_units.add(r.unit)
        emit(f"E2E attempt {attempt}: {len(passing)} passing, {len(failed_units)} failing, "
             f"{len(file_issues)} file problem(s)")
        if not failed_units and not file_issues:
            break
        if attempt == max_attempts:
            for n in failed_units:
                out.rejected[n] = f"still failing after {attempt} attempts"
            break
        static = file_issues + [f"{n}: {m}" for n, ms in unit_issues.items() for m in ms]
        fixed = router.call("bulk" if attempt == 1 else "hard", "e2e_fix", system=E2E_FIXER, schema=FixedTests,
                            prompt=f"APP MAP:\n{_fence(fm.summary())}{creds}\n\nCURRENT FILE:\n{_fence(code)}\n\n"
                                   f"FAILURES:\n{_fence(chr(10).join(failures + static))}")
        new_code = autofix(fixed.code, test_rel)
        if tf is None or file_issues:
            code = new_code
            continue
        try:
            merged, notes = merge_fix(tf, parse_test_file(new_code), failed_units)
        except SyntaxError:
            continue
        for note in notes:
            name, _, why = note.partition(": ")
            out.rejected[name] = why
        code = merged

    if not passing or run is None:
        return out
    # determinism: shuffled re-runs, app reset before each test
    outcomes = [{n: o for n, o in run.by_unit.items() if n in passing}]
    for seed in range(1, determinism_runs):
        again = runner.run([f"{test_rel}::{n}" for n in passing], seed=seed)
        outcomes.append({n: o for n, o in again.by_unit.items() if n in passing})
    for n, seen in flaky_units(outcomes).items():
        out.rejected[n] = f"flaky: outcomes {seen}"
    stable = [n for n in passing if n not in out.rejected]
    routes = run.routes_by_unit()
    sel = select_units({n: {f"{ROUTE}|{r}" for r in routes.get(n, set())} for n in stable}, set())
    for n in sel.redundant:
        out.rejected[n] = "redundant: exercises no app route the other accepted tests miss"
    out.accepted = {n: sorted(i.split("|", 1)[1] for i in gain) for n, gain in sel.accepted.items()}
    tf = parse_test_file(code)
    out.file_code = autofix(tf.render(keep=set(out.accepted)), test_rel)
    (out_dir / test_rel).write_text(out.file_code, encoding="utf-8")
    report = [f"# E2E tests for {base_url}", "", f"Explored {len(fm.pages)} pages. "
              f"**{len(out.accepted)} accepted**, {len(out.rejected)} rejected.", "", "| Test | Adds routes |",
              "|---|---|"] + [f"| `{n}` | {', '.join(r)} |" for n, r in out.accepted.items()]
    if out.rejected:
        report += ["", "| Rejected | Reason |", "|---|---|"] + [f"| `{n}` | {w} |" for n, w in out.rejected.items()]
    (out_dir / "report.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return out

