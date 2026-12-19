"""The JS/TS pipeline: baseline -> rank -> per target: write -> static gates -> run -> triage -> fix loop -> spec audit
-> determinism -> per-test coverage -> Stryker kill matrix -> set cover -> final full-suite check -> report.

The gates are the Python pipeline's (ADR 0002), measured with Jest and StrykerJS instead of coverage.py and the own
mutation engine (ADR 0010):
  1. Runs        - the file compiles and loads; each test executes
  2. Passes      - or its failure is a verified code bug (quoted doc comment + reproduced), reported separately
  3. Deterministic - passes TESTENG_DETERMINISM_RUNS times with Jest's --randomize, different seeds
  4. Adds value  - covers statements/branches nothing covered, or kills mutants that survived
  5. Clean       - static policy (no network, processes, file system, real clock/timers, focus/skip, mocking the
                   code under test; at least one non-constant expect) + the runtime guard
  6. Not redundant - greedy set cover (domain.gates.select_units)
  7. Not bug-locking - a passing test that asserts what the doc comment contradicts is dropped (spec audit + probe)
"""

from __future__ import annotations

import json
import posixpath
import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from ..adapters import git
from ..adapters.llm.router import LLMRouter
from ..config import Settings
from ..domain.gates import BRANCH, LINE, MUTANT, flaky_units, select_units
from ..domain.risk import risk_score
from ..domain.triage import verify_quote
from ..execution.workspace import Workspace
from ..ports import Sandbox
from . import agents
from .analysis import JsFunction, JsProject, find_functions, load_project, parse, text
from .runner import JestRun, JsRunner, JsSetupError, StrykerMutant, remove_workspace
from .testfile import JsTestFile, check_policy, count_expects, parse_test_file, unit_of

# Failure messages that mean the test itself is wrong (rules first; the LLM only sees what these do not settle).
_TEST_BUG = re.compile(r"is not a function|is not a constructor|is not defined|Cannot find module|"
                       r"Cannot read propert|SyntaxError|has no exported member|is not assignable|TS\d{4}|"
                       r"Exceeded timeout|testeng guard")
SUSPECTED = "suspected bug (reported separately)"
_ASSERTION = re.compile(r"expect\(received\)|expect\(function\)|toThrow|Expected|Received")


@dataclass
class JsUnit:
    name: str
    status: str                 # accepted | rejected | suspected_bug
    reason: str = ""
    code: str = ""
    items: list[str] = field(default_factory=list)
    round: int = 1


@dataclass
class JsBug:
    target: str
    test: str
    spec_quote: str
    explanation: str
    expected: str
    actual: str
    failure: str
    confidence: float
    repro: str


@dataclass
class JsTargetOutcome:
    key: str
    qualname: str
    file: str
    risk: float
    reasons: list[str]
    test_path: str
    file_code: str = ""
    units: list[JsUnit] = field(default_factory=list)
    bugs: list[JsBug] = field(default_factory=list)
    mutants_total: int = 0
    killed_before: int = 0
    killed_after: int = 0
    survivors: list[str] = field(default_factory=list)
    lines_total: int = 0
    lines_before: int = 0
    lines_after: int = 0
    branches_total: int = 0
    branches_before: int = 0
    branches_after: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def accepted(self) -> list[JsUnit]:
        return [u for u in self.units if u.status == "accepted"]


@dataclass
class JsRunResult:
    run_id: str
    out_dir: Path
    project: str
    language: str
    baseline: str
    targets: list[JsTargetOutcome] = field(default_factory=list)
    final_check: str = ""
    llm: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        d = asdict(self)
        d["out_dir"] = str(self.out_dir)
        return d


# ---------------------------------------------------------------------------------------------- coverage helpers
def _fn_lines(cov: dict, fn: JsFunction) -> set[int]:
    """Statement start lines inside the function (from Istanbul's statementMap)."""
    return {s["start"]["line"] for s in cov.get("statementMap", {}).values() if fn.info.contains(s["start"]["line"])}


def _covered_lines(cov: dict, fn: JsFunction) -> set[int]:
    return {m["start"]["line"] for sid, m in cov.get("statementMap", {}).items()
            if fn.info.contains(m["start"]["line"]) and cov.get("s", {}).get(sid, 0) > 0}


def _fn_branches(cov: dict, fn: JsFunction) -> dict[str, int]:
    """Branch outcome id ("<line>:<type>:<index>") -> hit count, for branches that start inside the function."""
    out = {}
    for bid, b in cov.get("branchMap", {}).items():
        line = b["loc"]["start"]["line"]
        if fn.info.contains(line):
            for i, hits in enumerate(cov.get("b", {}).get(bid, [])):
                out[f"{line}:{b['type']}:{i}"] = hits
    return out


def _items(cov: dict, fn: JsFunction) -> set[str]:
    f = fn.info.file
    items = {f"{LINE}|{f}|{ln}" for ln in _covered_lines(cov, fn)}
    items |= {f"{BRANCH}|{f}|{b}" for b, hits in _fn_branches(cov, fn).items() if hits > 0}
    return items


def _name_regex(name: str, tf: JsTestFile) -> str:
    if name not in tf.each:
        return f"^{re.escape(name)}$"
    from .testfile import _EACH_PLACEHOLDER

    return "^" + "".join(".+?" if _EACH_PLACEHOLDER.fullmatch(tok) else re.escape(tok)
                         for tok in re.split(f"({_EACH_PLACEHOLDER.pattern})", name) if tok) + "$"


def _unit_outcomes(run: JestRun, tf: JsTestFile) -> dict[str, tuple[str, str]]:
    """unit -> (passed|failed|missing, failure message). A test.each unit passes only if every row passes."""
    out: dict[str, tuple[str, str]] = {}
    for full, res in run.tests.items():
        unit = unit_of(full, tf)
        if unit is None:
            continue
        status, msg = out.get(unit, ("passed", ""))
        if res.status != "passed":
            status, msg = "failed", (msg + "\n" + f"[{full}] {res.message}").strip()
        out[unit] = (status, msg)
    for name in tf.tests:
        out.setdefault(name, ("missing", "the test did not run"))
    return out


# ---------------------------------------------------------------------------------------------- context
def _numbered(source: str, start: int, end: int) -> str:
    lines = source.splitlines()
    return "\n".join(f"{n:4d} {lines[n - 1]}" for n in range(start, min(end, len(lines)) + 1))


def _doc_start(source: str, lineno: int) -> int:
    """First line of the doc comment right above `lineno` (or `lineno` when there is none)."""
    lines = source.splitlines()
    n = lineno - 1
    if n >= 1 and lines[n - 1].strip().endswith("*/"):
        while n >= 1 and not lines[n - 1].lstrip().startswith("/*"):
            n -= 1
        return max(n, 1)
    return lineno


def _module_header(source: str, ext: str, limit: int = 2500) -> str:
    """Top-level imports, types and constants: everything that is not a function or class body."""
    src = source.encode("utf-8")
    keep = []
    for node in parse(source, ext).root_node.named_children:
        inner = node.named_children[0] if node.type == "export_statement" and node.named_children else node
        if inner.type in ("function_declaration", "class_declaration", "comment", "expression_statement"):
            continue
        if inner.type == "lexical_declaration" and any(
                d.child_by_field_name("value") is not None
                and d.child_by_field_name("value").type in ("arrow_function", "function_expression")
                for d in inner.named_children):
            continue
        keep.append(text(node, src))
    return "\n".join(keep)[:limit]


def _class_outline(source: str, ext: str, cls: str) -> str:
    src = source.encode("utf-8")
    for node in parse(source, ext).root_node.named_children:
        inner = node.named_children[0] if node.type == "export_statement" and node.named_children else node
        name = inner.child_by_field_name("name") if inner.type == "class_declaration" else None
        if name is None or text(name, src) != cls:
            continue
        body = inner.child_by_field_name("body")
        lines = [text(inner, src).split("{", 1)[0] + "{"]
        for m in body.named_children if body is not None else []:
            if m.type == "method_definition" and text(m.child_by_field_name("name"), src) == "constructor":
                lines.append("  " + text(m, src))
            elif m.type == "method_definition":
                lines.append("  " + text(m, src).split("{", 1)[0].strip() + " { ... }")
            else:
                lines.append("  " + text(m, src))
        return "\n".join(lines + ["}"])
    return ""


def _docs(root: Path, name: str, limit: int = 3) -> list[str]:
    out = []
    for md in sorted(root.glob("*.md")) + sorted((root / "docs").glob("**/*.md")):
        for section in re.split(r"\n(?=#)", md.read_text(encoding="utf-8", errors="replace")):
            if name in section:
                out.append(f"[{md.name}]\n{section.strip()[:1500]}")
                if len(out) >= limit:
                    return out
    return out


def _existing_tests(root: Path, proj: JsProject, name: str, limit: int = 3) -> list[str]:
    out = []
    for rel in proj.test_files:
        code = (root / rel).read_text(encoding="utf-8", errors="replace")
        if name in code:
            out.append(f"// {rel}\n{code[:2000]}")
            if len(out) >= limit:
                break
    return out


def import_line(proj: JsProject, fn: JsFunction, test_path: str) -> str:
    rel = posixpath.relpath(fn.module_path, posixpath.dirname(test_path))
    rel = rel if rel.startswith(".") else "./" + rel
    name = fn.info.class_name or fn.info.qualname
    pkg = json.loads((proj.root / "package.json").read_text(encoding="utf-8"))
    if proj.typescript:
        return f'import {{ {name} }} from "{rel}";'
    if pkg.get("type") == "module":
        return f'import {{ {name} }} from "{rel}{posixpath.splitext(fn.info.file)[1]}";'
    return f'const {{ {name} }} = require("{rel}");'


# ---------------------------------------------------------------------------------------------- pipeline
class JsPipeline:
    def __init__(self, cfg: Settings, router: LLMRouter, sandbox: Sandbox, emit: Callable[[str], None] = print):
        self.cfg = cfg
        self.router = router
        self.sandbox = sandbox
        self.emit = emit

    def run(self, repo: Path, *, top: int | None = None, only: list[str] | None = None,
            run_id: str | None = None, keep_workspace: bool = False) -> JsRunResult:
        repo = repo.resolve()
        proj = load_project(repo)
        run_id = run_id or f"js{datetime.now():%y%m%d-%H%M}-{uuid.uuid4().hex[:6]}"
        out_dir = self.cfg.data_dir / "js" / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        lang = "TypeScript" if proj.typescript else "JavaScript"
        self.emit(f"Run {run_id}: {proj.name} ({lang}, {len(proj.source_files)} source files, "
                  f"{len(proj.test_files)} test files, sandbox={self.sandbox.name})")
        ws = Workspace.create(repo, out_dir / "work")
        runner = JsRunner(self.sandbox, ws, self.cfg.generated_dir, timeout=self.cfg.suite_timeout_s)
        try:
            runner.prepare(repo)
            return self._run(proj, ws, runner, run_id, out_dir, lang, top or self.cfg.top, only)
        finally:
            close = getattr(self.sandbox, "close", None)
            if close:
                close()
            if not keep_workspace:
                remove_workspace(ws.root)

    def _run(self, proj: JsProject, ws: Workspace, runner: JsRunner, run_id: str, out_dir: Path, lang: str,
             top: int, only: list[str] | None) -> JsRunResult:
        self.emit("Measuring baseline: existing tests with statement and branch coverage")
        base = runner.jest(proj.test_files, coverage_of=proj.source_files)
        failing = sorted(n for n, t in base.tests.items() if t.status == "failed")
        if base.suite_errors:
            failing += [f"{f} (did not load)" for f in base.suite_errors]
        summary = f"{sum(t.status == 'passed' for t in base.tests.values())} passed, {len(failing)} failing"
        self.emit(f"Baseline: {summary}")
        result = JsRunResult(run_id, out_dir, proj.name, lang, summary)

        functions = [fn for f in proj.source_files
                     for fn in find_functions(f, (ws.root / f).read_text(encoding="utf-8")) if fn.exported]
        churn = git.churn(proj.root, self.cfg.churn_days) if git.is_repo(proj.root) else {}
        ranked = []
        for fn in functions:
            cov = base.coverage.get(fn.info.file, {})
            lines, covered = _fn_lines(cov, fn), _covered_lines(cov, fn)
            branches = _fn_branches(cov, fn)
            score, reasons = risk_score(
                complexity=fn.info.complexity, churn=churn.get(fn.info.file, 0),
                line_cov=len(covered) / len(lines) if lines else 1.0,
                branch_cov=(sum(1 for h in branches.values() if h) / len(branches)) if branches else None,
                statements=fn.info.statements)
            ranked.append((score, reasons, fn))
        ranked.sort(key=lambda r: (-r[0], r[2].info.key))
        if only:
            chosen = [r for r in ranked if r[2].info.qualname in only or r[2].info.name in only]
            missing = set(only) - {r[2].info.qualname for r in chosen} - {r[2].info.name for r in chosen}
            if missing:
                raise KeyError(f"no exported function named {', '.join(sorted(missing))}")
        else:
            chosen = ranked[:top]
        self.emit(f"Chose {len(chosen)} of {len(functions)} exported functions: "
                  + ", ".join(r[2].info.qualname for r in chosen))
        mutation_ok = runner.has_stryker() and not failing
        if not runner.has_stryker():
            self.emit("StrykerJS is not installed in the repo: the mutation gate is off (coverage gate only)")
        elif failing:
            self.emit("Existing tests fail, so StrykerJS cannot run: the mutation gate is off for this run")

        for i, (score, reasons, fn) in enumerate(chosen, 1):
            self.emit(f"[{i}/{len(chosen)}] {fn.info.qualname} (risk {score:.2f}: {'; '.join(reasons)})")
            t = _Target(self, proj, ws, runner, fn, base, score, reasons, lang, mutation_ok)
            result.targets.append(t.process())

        self._final_check(proj, ws, runner, result)
        result.llm = asdict(self.router.stats)
        self._write(result, ws)
        return result

    def _final_check(self, proj: JsProject, ws: Workspace, runner: JsRunner, result: JsRunResult) -> None:
        files = [t for t in result.targets if t.accepted]
        if not files:
            result.final_check = "nothing accepted"
            return
        self.emit(f"Final check: full suite + {len(files)} generated file(s), shuffled, twice")
        paths = proj.test_files + [t.test_path for t in files]
        broken: dict[str, set[str]] = {}
        for seed in (101, 202):
            run = runner.jest(paths, seed=seed)
            for t in files:
                tf = parse_test_file(t.file_code, posixpath.splitext(t.test_path)[1])
                for unit, (status, _) in _unit_outcomes(run, tf).items():
                    if status != "passed":
                        broken.setdefault(t.key, set()).add(unit)
        for t in files:
            bad = broken.get(t.key, set())
            if not bad:
                continue
            for u in t.units:
                if u.name in bad and u.status == "accepted":
                    u.status, u.reason = "rejected", "failed in the full-suite check (interacts with other tests)"
            tf = parse_test_file(t.file_code, posixpath.splitext(t.test_path)[1])
            t.file_code = tf.render([u.name for u in t.accepted], prune=True) if t.accepted else ""
            ws.write(t.test_path, t.file_code) if t.file_code else ws.remove(t.test_path)
        n_bad = sum(len(b) for b in broken.values())
        result.final_check = "all accepted tests pass with the full suite" if not n_bad else \
            f"{n_bad} test(s) dropped: they failed together with the full suite"

    def _write(self, result: JsRunResult, ws: Workspace) -> None:
        out = result.out_dir
        for t in result.targets:
            if t.file_code:
                dest = out / "accepted" / t.test_path
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(t.file_code, encoding="utf-8")
            for i, b in enumerate(t.bugs, 1):
                dest = out / "bugs" / f"{t.qualname.replace('.', '_')}-{i}{posixpath.splitext(t.test_path)[1]}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(b.repro, encoding="utf-8")
        (out / "result.json").write_text(json.dumps(result.to_json(), indent=1), encoding="utf-8")
        (out / "report.md").write_text(report_markdown(result), encoding="utf-8")


class _Target:
    """One function through the gates. Kept separate so the state of a target never leaks into the next."""

    def __init__(self, p: JsPipeline, proj: JsProject, ws: Workspace, runner: JsRunner, fn: JsFunction,
                 base: JestRun, score: float, reasons: list[str], lang: str, mutation_ok: bool):
        self.p, self.cfg, self.proj, self.ws, self.runner, self.fn = p, p.cfg, proj, ws, runner, fn
        self.ext = ".ts" if proj.typescript else posixpath.splitext(fn.info.file)[1]
        stem = posixpath.splitext(posixpath.basename(fn.info.file))[0]
        self.test_path = f"{self.cfg.generated_dir}/{stem}.{fn.info.qualname}.test{self.ext}"
        source = ws.read(fn.info.file)
        self.out = JsTargetOutcome(fn.info.key, fn.info.qualname, fn.info.file, score, reasons, self.test_path)
        self.ctx = agents.JsContext(
            qualname=fn.info.qualname, file=fn.info.file, language=lang,
            import_line=import_line(proj, fn, self.test_path), test_path=self.test_path,
            function_source=_numbered(source, _doc_start(source, fn.info.lineno), fn.info.end_lineno),
            doc=fn.info.docstring, module_header=_module_header(source, posixpath.splitext(fn.info.file)[1]),
            class_outline=_class_outline(source, posixpath.splitext(fn.info.file)[1], fn.info.class_name)
            if fn.info.class_name else "",
            existing_tests=_existing_tests(ws.root, proj, fn.info.name), docs=_docs(ws.root, fn.info.name))
        self.spec_sources = [fn.info.docstring, source, *self.ctx.docs]
        self.spec_docs = "\n\n".join(self.ctx.docs)
        cov = base.coverage.get(fn.info.file, {})
        self.all_lines = _fn_lines(cov, fn)
        self.all_branches = set(_fn_branches(cov, fn))
        self.covered = _items(cov, fn)
        self.mutation_ok = mutation_ok
        self.survivors: dict[str, StrykerMutant] = {}
        self.accepted_tf = JsTestFile()
        self.label = fn.info.qualname

    def emit(self, msg: str) -> None:
        self.p.emit(f"{self.label}: {msg}")

    # -------------------------------------------------------------- main loop
    def process(self) -> JsTargetOutcome:
        o = self.out
        o.lines_total, o.branches_total = len(self.all_lines), len(self.all_branches)
        o.lines_before = sum(1 for i in self.covered if i.startswith(LINE + "|"))
        o.branches_before = sum(1 for i in self.covered if i.startswith(BRANCH + "|"))
        if self.mutation_ok:
            self.emit("running StrykerJS against the existing tests")
            try:
                mutants = self._mutate()
            except JsSetupError as e:
                self.mutation_ok = False
                o.notes.append(f"mutation gate off: {e}")
                mutants = []
            o.mutants_total = len(mutants)
            o.killed_before = sum(1 for m in mutants if m.killed)
            self.survivors = {m.key: m for m in mutants if not m.killed}
        for rnd in range(1, self.cfg.max_rounds + 1):
            gaps = self._gaps()
            if rnd > 1 and not gaps:
                break
            self.emit(f"round {rnd}, writing tests ({gaps} uncovered items, {len(self.survivors)} surviving mutants)")
            self._round(rnd)
        o.killed_after = o.mutants_total - len(self.survivors)
        o.survivors = [m.describe() for m in self.survivors.values()]
        o.lines_after = sum(1 for i in self.covered if i.startswith(LINE + "|"))
        o.branches_after = sum(1 for i in self.covered if i.startswith(BRANCH + "|"))
        o.file_code = self.accepted_tf.render(prune=True) if self.accepted_tf.tests else ""
        if o.file_code:
            self.ws.write(self.test_path, o.file_code)
        else:
            self.ws.remove(self.test_path)
        self.emit(f"{len(o.accepted)} accepted, {sum(u.status == 'rejected' for u in o.units)} rejected, "
                  f"{len(o.bugs)} suspected bug(s)" + (f"; mutants killed {o.killed_before} -> {o.killed_after} of "
                                                       f"{o.mutants_total}" if o.mutants_total else ""))
        return o

    def _gaps(self) -> int:
        lines = {f"{LINE}|{self.fn.info.file}|{ln}" for ln in self.all_lines}
        branches = {f"{BRANCH}|{self.fn.info.file}|{b}" for b in self.all_branches}
        return len((lines | branches) - self.covered) + len(self.survivors)

    def _mutate(self) -> list[StrykerMutant]:
        ms = self.runner.stryker(self.fn.info.file, self.fn.info.lineno, self.fn.info.end_lineno)
        return [m for m in ms if m.status not in ("CompileError", "RuntimeError", "Ignored", "Pending")]

    def _refresh_ctx(self) -> None:
        f = self.fn.info.file
        self.ctx.uncovered_lines = sorted(ln for ln in self.all_lines if f"{LINE}|{f}|{ln}" not in self.covered)
        self.ctx.uncovered_branches = sorted(b for b in self.all_branches if f"{BRANCH}|{f}|{b}" not in self.covered)
        self.ctx.survivors = [m.describe() for m in self.survivors.values()]
        self.ctx.current_file = self.accepted_tf.render() if self.accepted_tf.tests else ""

    # -------------------------------------------------------------- one round
    def _round(self, rnd: int) -> None:
        try:
            self._round_inner(rnd)
        finally:
            # only accepted tests may stay in the workspace: later targets run StrykerJS over the whole suite,
            # and a failing candidate left behind would stop its initial test run
            if self.accepted_tf.tests:
                self.ws.write(self.test_path, self.accepted_tf.render())
            else:
                self.ws.remove(self.test_path)

    def _round_inner(self, rnd: int) -> None:
        self._refresh_ctx()
        try:
            code = agents.write_tests(self.p.router, self.ctx).code
        except Exception as e:   # noqa: BLE001 - a broken answer ends this round, not the run
            self.out.notes.append(f"round {rnd}: the writer failed ({type(e).__name__}: {e})")
            return
        passing, tf = self._run_and_fix(code, rnd)
        if not passing:
            return
        passing = self._audit(tf, passing)
        passing = self._determinism(tf, passing)
        if not passing:
            return
        candidates = self._value(tf, passing)
        sel = select_units(candidates, self.covered)
        for name in passing:
            unit = JsUnit(name, "rejected", code=tf.tests[name], round=rnd)
            if name in sel.accepted:
                unit.status, unit.items = "accepted", sorted(sel.accepted[name])
                unit.reason = self._describe_gain(sel.accepted[name])
                self.covered |= sel.accepted[name]
                self.accepted_tf.tests[name] = tf.tests[name]
                if name in tf.each:
                    self.accepted_tf.each.add(name)
                for item in sel.accepted[name]:
                    if item.startswith(MUTANT + "|"):
                        self.survivors.pop(item.split("|", 1)[1], None)
            else:
                unit.reason = "redundant: adds no statement, branch or mutant kill that is not already covered"
            self.out.units.append(unit)
        if self.accepted_tf.tests:
            # the newest preamble (imports may have grown) with every test accepted so far
            self.accepted_tf.preamble = tf.preamble

    @staticmethod
    def _describe_gain(items: set[str]) -> str:
        n = {k: sum(1 for i in items if i.startswith(k + "|")) for k in (LINE, BRANCH, MUTANT)}
        parts = [f"{n[LINE]} statement line(s)" if n[LINE] else "", f"{n[BRANCH]} branch(es)" if n[BRANCH] else "",
                 f"{n[MUTANT]} mutant kill(s)" if n[MUTANT] else ""]
        return "adds " + ", ".join(p for p in parts if p)

    def _render_with_accepted(self, tf: JsTestFile, names: list[str]) -> str:
        """The candidate file holds only new tests; earlier accepted ones stay in the file so the run is realistic."""
        merged = JsTestFile(preamble=tf.preamble, tests={**self.accepted_tf.tests,
                                                         **{n: tf.tests[n] for n in names}})
        return merged.render()

    def _run_and_fix(self, code: str, rnd: int) -> tuple[list[str], JsTestFile]:
        """Static gates + run + triage + fix loop. Returns the names of new tests that pass, and the file."""
        router, attempts = self.p.router, self.cfg.max_attempts
        rejected: dict[str, str] = {}
        tf = parse_test_file(code, self.ext)
        for attempt in range(1, attempts + 1):
            tf = parse_test_file(code, self.ext)
            new = [n for n in tf.tests if n not in self.accepted_tf.tests and n not in rejected]
            policy = check_policy(tf, module_paths={self._import_spec()})
            file_issues = tf.issues + policy.get("", [])
            unit_issues = {n: v for n, v in policy.items() if n and n in new}
            failures: dict[str, str] = {}
            passing: list[str] = []
            if not file_issues:
                clean = [n for n in new if n not in unit_issues]
                self.ws.write(self.test_path, self._render_with_accepted(tf, clean))
                run = self.runner.jest([self.test_path])
                if run.suite_errors or run.timed_out:
                    msg = "\n".join(run.suite_errors.values()) or "the test file timed out"
                    file_issues.append(f"the test file failed to load or compile:\n{msg[:2500]}")
                else:
                    outcomes = _unit_outcomes(run, tf)
                    passing = [n for n in clean if outcomes[n][0] == "passed"]
                    failures = {n: outcomes[n][1] for n in clean if outcomes[n][0] != "passed"}
            test_bugs = self._triage(tf, failures, rejected)
            static = file_issues + [f"{n}: {'; '.join(v)}" for n, v in unit_issues.items()]
            if not test_bugs and not static:
                break

            if attempt == attempts:
                self._give_up(rejected, f"still failing after {attempts} attempts", test_bugs, unit_issues,
                              file_issues, new)
                passing = [] if file_issues else passing
                break
            tier = "hard" if attempt >= self.cfg.hard_after_attempts else "bulk"
            self.emit(f"fixing {len(test_bugs) + len(static)} problem(s) (attempt {attempt + 1}, {tier} model)")
            try:
                fixed = agents.fix_tests(router, self.ctx, tf.render(), test_bugs, static, tier).code
            except Exception as e:   # noqa: BLE001
                self.out.notes.append(f"round {rnd}: the fixer failed ({type(e).__name__}: {e})")
                self._give_up(rejected, "the fixer failed", test_bugs, unit_issues, file_issues, new)
                passing = [] if file_issues else passing
                break
            code = self._no_weakening(tf, fixed)
            after = parse_test_file(code, self.ext)
            if not after.issues:
                for n in new:
                    if n not in after.tests and n not in rejected:
                        why = "; ".join(unit_issues.get(n, [])) or (test_bugs.get(n, "")[:200])
                        rejected[n] = "removed by the fixer" + (f" ({why})" if why else "")
        for n, why in rejected.items():
            if why != SUSPECTED:   # suspected bugs were recorded by the triage
                self.out.units.append(JsUnit(n, "rejected", why, tf.tests.get(n, ""), round=rnd))
        return [n for n in passing if n not in rejected], tf

    @staticmethod
    def _give_up(rejected: dict[str, str], why: str, test_bugs: dict[str, str], unit_issues: dict[str, list[str]],
                 file_issues: list[str], new: list[str]) -> None:
        for n in test_bugs:
            rejected[n] = f"{why}: {test_bugs[n][:200]}"
        for n, v in unit_issues.items():
            rejected[n] = "static gate: " + "; ".join(v)
        if file_issues:
            rejected.update({n: "the file never compiled: " + file_issues[0][:200] for n in new if n not in rejected})

    def _import_spec(self) -> str:
        m = re.search(r"""['"]([^'"]+)['"]""", self.ctx.import_line)
        return m.group(1) if m else ""

    def _no_weakening(self, before: JsTestFile, fixed_code: str) -> str:
        """A fixed test with fewer expect() calls than before, or that is skipped, keeps its old version (it will be
        rejected if it still fails). Accepted tests are never changed by a fix."""
        after = parse_test_file(fixed_code, self.ext)
        if after.issues:
            return fixed_code   # the fixer may be repairing a syntax error; the next attempt judges it
        for name, old in before.tests.items():
            new = after.tests.get(name)
            if name in self.accepted_tf.tests:
                after.tests[name] = self.accepted_tf.tests[name]
            elif new is not None and count_expects(new) < count_expects(old):
                after.tests[name] = old
        return after.render()

    # -------------------------------------------------------------- triage
    def _triage(self, tf: JsTestFile, failures: dict[str, str], rejected: dict[str, str]) -> dict[str, str]:
        """Rules first, then the hard model for assertion failures. Returns the failures to send to the fixer."""
        if not failures:
            return {}
        to_fix: dict[str, str] = {}
        ambiguous: dict[str, str] = {}
        for name, msg in failures.items():
            if "testeng guard" in msg:
                rejected[name] = "runtime guard: tried to start a process or open a connection"
            elif _TEST_BUG.search(msg) or not _ASSERTION.search(msg):
                to_fix[name] = msg
            else:
                ambiguous[name] = msg
        if not ambiguous:
            return to_fix
        self.emit(f"classifying {len(ambiguous)} assertion failure(s)")
        try:
            verdicts = agents.classify_failures(self.p.router, self.ctx, {n: tf.tests[n] for n in ambiguous},
                                                ambiguous, self.spec_docs).failures
        except Exception as e:   # noqa: BLE001
            self.out.notes.append(f"classifier failed ({type(e).__name__}); failures treated as test bugs")
            return {**to_fix, **ambiguous}
        by_name = {v.test: v for v in verdicts}
        for name, msg in ambiguous.items():
            v = by_name.get(name)
            if (v is not None and v.verdict == "code_bug" and v.confidence >= self.cfg.bug_min_confidence
                    and verify_quote(v.spec_quote, self.spec_sources) and self._reproduces(tf, name)):
                self.emit(f"suspected bug found by '{name}'")
                repro = JsTestFile(preamble=tf.preamble, tests={name: tf.tests[name]}).render(prune=True)
                self.out.bugs.append(JsBug(self.fn.info.key, name, v.spec_quote, v.reasoning, v.expected, v.actual,
                                           msg[:600], v.confidence, repro))
                self.out.units.append(JsUnit(name, "suspected_bug", "reproduces a documented-behaviour violation",
                                             tf.tests[name]))
                rejected[name] = SUSPECTED
            else:
                to_fix[name] = msg
        return to_fix

    def _reproduces(self, tf: JsTestFile, name: str) -> bool:
        """The failing test, alone in its own file, fails again twice: a deterministic failure, not an accident."""
        probe = f"{self.cfg.generated_dir}/_repro{self.ext.replace('.', '.test.', 1)}"
        self.ws.write(probe, JsTestFile(preamble=tf.preamble, tests={name: tf.tests[name]}).render())
        try:
            for seed in (1, 2):
                run = self.runner.jest([probe], seed=seed)
                if run.suite_errors or _unit_outcomes(run, tf).get(name, ("missing", ""))[0] != "failed":
                    return False
            return True
        finally:
            self.ws.remove(probe)

    # -------------------------------------------------------------- gate 7: spec audit
    def _audit(self, tf: JsTestFile, passing: list[str]) -> list[str]:
        if not (self.cfg.spec_audit and self.fn.info.docstring and passing):
            return passing
        self.emit(f"auditing {len(passing)} passing test(s) against the doc comment")
        try:
            audit = agents.audit_against_spec(self.p.router, self.ctx, tf.render(passing), self.spec_docs)
        except Exception as e:   # noqa: BLE001
            self.out.notes.append(f"spec audit failed ({type(e).__name__}); skipped")
            return passing
        keep = list(passing)
        for c in audit.contradictions:
            if c.test not in keep or not verify_quote(c.spec_quote, self.spec_sources):
                continue
            check = (f"expect(() => {c.call}).toThrow({c.spec_expected})" if c.throws
                     else f"expect({c.call}).toEqual({c.spec_expected})")
            probe_tf = JsTestFile(preamble=tf.preamble, tests={"testeng spec probe": (
                f'test("testeng spec probe", () => {{\n  {check};\n}});')})
            probe = f"{self.cfg.generated_dir}/_probe{self.ext.replace('.', '.test.', 1)}"
            self.ws.write(probe, probe_tf.render())
            try:
                run = self.runner.jest([probe])
            finally:
                self.ws.remove(probe)
            outcome = _unit_outcomes(run, probe_tf).get("testeng spec probe", ("missing", ""))
            if run.suite_errors or outcome[0] != "failed":
                continue   # the probe passed (the audit was wrong) or did not compile: keep the test
            self.emit(f"'{c.test}' asserts {c.asserted} where the doc says {c.spec_expected}: dropped (bug-locking)")
            keep.remove(c.test)
            self.out.units.append(JsUnit(c.test, "rejected", f"bug-locking: asserts {c.asserted} for {c.call}, the "
                                         f"doc comment says {c.spec_expected}", tf.tests[c.test]))
            if not any(verify_quote(c.spec_quote, [b.spec_quote]) for b in self.out.bugs):
                self.out.bugs.append(JsBug(self.fn.info.key, c.test, c.spec_quote,
                                           f"{c.call} returns {c.asserted}; the documentation implies "
                                           f"{c.spec_expected}.", c.spec_expected, c.asserted,
                                           outcome[1][:600], 0.9, probe_tf.render()))
        return keep

    # -------------------------------------------------------------- gate 3: determinism
    def _determinism(self, tf: JsTestFile, passing: list[str]) -> list[str]:
        if not passing:
            return passing
        runs = self.cfg.determinism_runs
        self.emit(f"{len(passing)} passing test(s), checking determinism ({runs} shuffled runs)")
        self.ws.write(self.test_path, self._render_with_accepted(tf, passing))
        outcomes = []
        for seed in range(1, runs + 1):
            run = self.runner.jest([self.test_path], seed=seed)
            outcomes.append({n: s for n, (s, _) in _unit_outcomes(run, tf).items() if n in passing})
        flaky = flaky_units(outcomes)
        for name, seen in flaky.items():
            self.out.units.append(JsUnit(name, "rejected", f"flaky: outcomes {', '.join(seen)} across shuffled runs",
                                         tf.tests[name]))
        return [n for n in passing if n not in flaky and all(o.get(n) == "passed" for o in outcomes)]

    # -------------------------------------------------------------- gates 4 + 6 inputs: what each test adds
    def _value(self, tf: JsTestFile, passing: list[str]) -> dict[str, set[str]]:
        self.emit(f"measuring what each of {len(passing)} test(s) adds (coverage per test"
                  + (", StrykerJS kill matrix)" if self.mutation_ok and self.survivors else ")"))
        self.ws.write(self.test_path, self._render_with_accepted(tf, passing))
        items: dict[str, set[str]] = {}
        for name in passing:
            run = self.runner.jest([self.test_path], coverage_of=[self.fn.info.file], only=_name_regex(name, tf))
            items[name] = _items(run.coverage.get(self.fn.info.file, {}), self.fn)
        if self.mutation_ok and self.survivors:
            try:
                for m in self._mutate():
                    if m.key not in self.survivors:
                        continue
                    for killer in m.killed_by:
                        unit = unit_of(killer, tf)
                        if unit in items:
                            items[unit].add(f"{MUTANT}|{m.key}")
            except JsSetupError as e:
                self.out.notes.append(f"kill matrix unavailable: {e}")
        return items


# ---------------------------------------------------------------------------------------------- report
def _pct(a: int, b: int) -> str:
    return f"{a / b:.0%}" if b else "n/a"


def report_markdown(r: JsRunResult) -> str:
    acc = sum(len(t.accepted) for t in r.targets)
    rej = sum(1 for t in r.targets for u in t.units if u.status == "rejected")
    bugs = [b for t in r.targets for b in t.bugs]
    lines = [f"# testeng JS/TS run {r.run_id}", "",
             f"**Project:** {r.project} ({r.language}) · **Baseline:** {r.baseline} · **Final check:** "
             f"{r.final_check}", "",
             f"**{acc} tests accepted**, {rej} rejected, {len(bugs)} suspected bug(s). LLM calls: "
             f"{r.llm.get('cloud_calls', 0)} cloud, {r.llm.get('local_calls', 0)} local, "
             f"{r.llm.get('cached_calls', 0)} from cache.", "",
             "## Targets", "",
             "| # | Function | Risk | Statement lines | Branches | Mutants killed (StrykerJS) | Accepted |",
             "|---|---|---|---|---|---|---|"]
    for i, t in enumerate(r.targets, 1):
        mut = f"{t.killed_before} -> {t.killed_after} of {t.mutants_total}" if t.mutants_total else "n/a"
        lines.append(f"| {i} | `{t.qualname}` ({t.file}) | {t.risk:.2f} | {_pct(t.lines_before, t.lines_total)} -> "
                     f"{_pct(t.lines_after, t.lines_total)} | {_pct(t.branches_before, t.branches_total)} -> "
                     f"{_pct(t.branches_after, t.branches_total)} | {mut} | {len(t.accepted)} |")
    if bugs:
        lines += ["", "## Suspected bugs", "", "Leads for a person to check, not verdicts. Each comes with a test "
                  "that reproduces it."]
        for b in bugs:
            lines += ["", f"### `{b.target}` ({b.test}), confidence {b.confidence:.0%}", "", b.explanation, "",
                      f"- **Spec says:** \"{b.spec_quote}\""]
            lines += [f"- **{k}:** {v}" for k, v in (("Expected", b.expected), ("Actual", b.actual)) if v.strip()]
            lines += [f"- **Failure:** `{b.failure.splitlines()[0][:200] if b.failure else ''}`", "", "```ts",
                      b.repro.rstrip(), "```"]
    lines += ["", "## Tests", "", "| Target | Test | Status | Why |", "|---|---|---|---|"]
    for t in r.targets:
        for u in t.units:
            lines.append(f"| `{t.qualname}` | {u.name} | {u.status} | {u.reason.replace('|', '/')[:160]} |")
    notes = [f"- `{t.qualname}`: {n}" for t in r.targets for n in t.notes]
    if notes:
        lines += ["", "## Notes", "", *notes]
    return "\n".join(lines) + "\n"
