"""Working with generated test files at the level of single test functions ("units").

A generated file is split into a *header* (imports, helpers, fixtures, constants) and *units* (top-level `test_*`
functions). Every gate is applied per unit, so one bad test does not sink the good ones in the same file. The Fixer's
output is merged back unit by unit, and a fix that weakens a test is refused (see `weakening_issues`).
"""

from __future__ import annotations

import ast
import builtins
import re
from dataclasses import dataclass, field

_ASSERT_HELPERS = ("raises", "approx", "warns", "deprecated_call")
_MOCK_ASSERT = re.compile(r"^assert_(called|not_called|any_call|has_calls|awaited)")


@dataclass
class Unit:
    name: str
    code: str
    start: int  # 1-based, includes decorators
    end: int
    decorators: list[str] = field(default_factory=list)


@dataclass
class TestFile:
    __test__ = False  # not a pytest test class

    code: str
    header: list[tuple[int, int]]  # line spans of non-test top-level statements, in order
    units: dict[str, Unit]
    order: list[tuple[str, object]]  # ("header", (start, end)) / ("unit", name), in file order
    problems: list[str] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return self.code.splitlines()

    def header_code(self) -> str:
        lines = self.lines
        return "\n".join("\n".join(lines[s - 1:e]) for s, e in self.header)

    def render(self, keep: set[str] | None = None, replace: dict[str, str] | None = None) -> str:
        """Rebuild the file keeping only units in `keep` (all when None), optionally swapping unit code."""
        lines = self.lines
        replace = replace or {}
        parts: list[str] = []
        for kind, item in self.order:
            if kind == "header":
                s, e = item  # type: ignore[misc]
                parts.append("\n".join(lines[s - 1:e]))
            elif keep is None or item in keep:
                parts.append(replace.get(item, self.units[item].code))  # type: ignore[arg-type]
        return _join_blocks(parts)


def _join_blocks(parts: list[str]) -> str:
    out: list[str] = []
    prev_import = False
    for p in parts:
        is_import = p.lstrip().startswith(("import ", "from "))
        if out:
            out.append("\n" if (prev_import and is_import) else "\n\n\n")
        out.append(p.rstrip())
        prev_import = is_import
    return "".join(out) + "\n"


def _span(node: ast.stmt) -> tuple[int, int]:
    start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
    return start, node.end_lineno or node.lineno


def parse_test_file(code: str) -> TestFile:
    """Split into header and units. Raises SyntaxError for code that does not parse."""
    tree = ast.parse(code)
    lines = code.splitlines()
    header: list[tuple[int, int]] = []
    units: dict[str, Unit] = {}
    order: list[tuple[str, object]] = []
    problems: list[str] = []
    for node in tree.body:
        s, e = _span(node)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test"):
            if node.name in units:
                problems.append(f"{node.name} is defined twice (the second definition hides the first)")
                old = units.pop(node.name)
                order.remove(("unit", old.name))
            units[node.name] = Unit(node.name, "\n".join(lines[s - 1:e]), s, e,
                                    [ast.unparse(d) for d in node.decorator_list])
            order.append(("unit", node.name))
        else:
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                problems.append(f"class {node.name}: write top-level test functions instead of test classes")
            header.append((s, e))
            order.append(("header", (s, e)))
    return TestFile(code, header, units, order, problems)


def _unit_node(code: str) -> ast.FunctionDef | ast.AsyncFunctionDef:
    tree = ast.parse(code)
    node = tree.body[0]
    assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    return node


def _is_const(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant)


def count_checks(unit_code: str) -> int:
    """Assertions in a test: assert statements, pytest.raises/approx/warns, mock.assert_called*()."""
    n = 0
    for node in ast.walk(_unit_node(unit_code)):
        if isinstance(node, ast.Assert) and not _is_const(node.test):
            n += 1
        elif isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
            if name in _ASSERT_HELPERS and name != "approx":
                n += 1
            elif _MOCK_ASSERT.match(name):
                n += 1
    return n


def weakening_issues(before: str, after: str, *, allow_fewer: bool = False) -> list[str]:
    """Ways in which `after` (the Fixer's version of a test) checks less than `before`.

    A failing test may be fixed by correcting a wrong expected value, but never by checking less: fewer assertions,
    `assert True`, skips, broad `pytest.raises(Exception)` or swallowing AssertionError are all refused.
    """
    issues: list[str] = []
    a = _unit_node(after)
    if count_checks(after) < count_checks(before) and not allow_fewer:
        issues.append(f"has fewer checks ({count_checks(after)} vs {count_checks(before)})")
    for node in ast.walk(a):
        if isinstance(node, ast.Assert) and _is_const(node.test):
            issues.append("asserts a constant")
        if isinstance(node, ast.Call):
            text = ast.unparse(node.func)
            if text in ("pytest.skip", "pytest.xfail", "pytest.importorskip"):
                issues.append(f"calls {text}")
            if text == "pytest.raises" and node.args and ast.unparse(node.args[0]) in ("Exception", "BaseException"):
                before_broad = "pytest.raises(Exception" in before or "pytest.raises(BaseException" in before
                if not before_broad:
                    issues.append("broadens pytest.raises to Exception")
        if isinstance(node, ast.ExceptHandler):
            caught = ast.unparse(node.type) if node.type else ""
            if not caught or "AssertionError" in caught or caught in ("Exception", "BaseException"):
                issues.append(f"swallows exceptions (except {caught or ':'})")
    for d in a.decorator_list:
        text = ast.unparse(d)
        if "mark.skip" in text or "mark.xfail" in text:
            issues.append(f"adds @{text}")
    return sorted(set(issues))


def merge_fix(previous: TestFile, fixed: TestFile, failing: set[str],
              may_drop_checks: set[str] = frozenset()) -> tuple[str, list[str]]:
    """Take the Fixer's version only for the failing units; passing units stay exactly as they were.

    Returns the merged file and notes about refused changes. The header (imports, fixtures) comes from the fixed
    file, since a fix often needs a new import.
    """
    notes: list[str] = []
    chosen: dict[str, str] = {}
    for name, unit in previous.units.items():
        if name in failing and name in fixed.units:
            # `may_drop_checks`: tests told to remove the check that exposes an already reported bug
            issues = weakening_issues(unit.code, fixed.units[name].code, allow_fewer=name in may_drop_checks)
            if issues:
                notes.append(f"{name}: fix refused, it {'; '.join(issues)}")
                chosen[name] = unit.code
            else:
                chosen[name] = fixed.units[name].code
        elif name in failing:
            notes.append(f"{name}: dropped by the Fixer")
        else:
            chosen[name] = unit.code
    for name, unit in fixed.units.items():  # tests the Fixer added (they face every gate like the rest)
        if name not in previous.units:
            chosen[name] = unit.code
    lines = fixed.lines
    parts = ["\n".join(lines[s - 1:e]) for s, e in fixed.header]
    order = [n for n in previous.units if n in chosen] + [n for n in fixed.units if n not in previous.units]
    parts += [chosen[n] for n in order]
    return _join_blocks(parts), notes


_SETTINGS_LINE = "@settings(derandomize=True, deadline=None, database=None, max_examples=50)"


def stabilise_hypothesis(code: str) -> str:
    """Make Hypothesis tests deterministic: every @given test gets a derandomized @settings (replacing any other).

    Without this a property test can pass four times and fail the fifth, and the determinism gate would reject a
    test that is actually fine. database=None also stops Hypothesis writing a .hypothesis folder.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    lines = code.splitlines()
    edits: list[tuple[int, int, str | None]] = []  # (line index, indent, replacement or None to insert)
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        decos = node.decorator_list
        if not any("given" in ast.unparse(d).split("(")[0] for d in decos):
            continue
        settings = [d for d in decos if ast.unparse(d).split("(")[0].split(".")[-1] == "settings"]
        if settings and "derandomize=True" in ast.unparse(settings[0]).replace(" ", ""):
            continue
        if settings and settings[0].lineno == settings[0].end_lineno:
            edits.append((settings[0].lineno - 1, settings[0].col_offset - 1, _SETTINGS_LINE))
        elif not settings:
            first = min(d.lineno for d in decos)
            edits.append((first - 1, node.col_offset, None))
    if not edits:
        return code
    for idx, indent, repl in sorted(edits, reverse=True):
        if repl is None:
            lines.insert(idx, " " * indent + _SETTINGS_LINE)
        else:
            lines[idx] = " " * max(indent, 0) + repl
    out = "\n".join(lines) + "\n"
    if not re.search(r"^from hypothesis import .*\bsettings\b", out, re.M):
        out = _add_import(out, "from hypothesis import settings")
    return out


def _add_import(code: str, line: str) -> str:
    lines = code.splitlines()
    insert_at = 0
    for i, text in enumerate(lines):
        if text.startswith(("import ", "from ")):
            insert_at = i + 1
            if text.startswith("from __future__"):
                continue
    lines.insert(insert_at, line)
    return "\n".join(lines) + "\n"


def unit_repro(file: TestFile, unit: str) -> str:
    """A standalone file containing the header and one unit: the minimal reproducing test of a bug report."""
    return file.render(keep={unit})


def _defined(code: str) -> tuple[set[str], bool]:
    """Names a header statement defines, and whether it is an import."""
    try:
        node = ast.parse(code).body[0]
    except (SyntaxError, IndexError):
        return set(), False
    if isinstance(node, ast.Import | ast.ImportFrom):
        return {(a.asname or a.name).split(".")[0] for a in node.names}, True
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return {node.name}, False
    if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}, False
    return set(), False


def _only_new_imports(text: str, taken: set[str]) -> str | None:
    """An import statement reduced to the names it adds beyond `taken`; None when it adds nothing."""
    try:
        node = ast.parse(text).body[0]
    except (SyntaxError, IndexError):
        return text
    if not isinstance(node, ast.Import | ast.ImportFrom):
        return text
    keep = [a for a in node.names if (a.asname or a.name).split(".")[0] not in taken or a.name == "*"]
    if not keep:
        return None
    if len(keep) == len(node.names):
        return text
    node.names = keep
    return ast.unparse(node)


def append_round(accepted: TestFile | None, new: TestFile) -> tuple[str, list[str]]:
    """Add a later round's new tests to the accepted file without disturbing the accepted tests.

    The accepted header and tests stay as they are. New header statements are added unless they redefine a name the
    accepted header already defines (a changed fixture could break accepted tests); new tests are added unless their
    name is taken.
    """
    if accepted is None or not accepted.units:
        return new.code, []
    notes: list[str] = []
    a_lines, n_lines = accepted.lines, new.lines
    header = ["\n".join(a_lines[s - 1:e]) for s, e in accepted.header]
    texts = {h.strip() for h in header}
    names: set[str] = set()
    for h in header:
        names |= _defined(h)[0]
    imports_end = max((i + 1 for i, h in enumerate(header) if _defined(h)[1]), default=0)
    for s, e in new.header:
        text = "\n".join(n_lines[s - 1:e])
        if text.strip() in texts:
            continue
        defined, is_import = _defined(text)
        if is_import:
            # `from m import a, b` when `a` is already imported: add only `b` (a second `a` fails lint as F811)
            text = _only_new_imports(text, names)
            if text is None:
                continue
            defined = _defined(text)[0]
            header.insert(imports_end, text)   # with the other imports, not after the fixtures
            imports_end += 1
            names |= defined
            continue
        if defined & names:
            notes.append(f"kept the accepted definition of {', '.join(sorted(defined & names))}")
            continue
        header.append(text)
        names |= defined
    units = [u.code for u in accepted.units.values()]
    for name, unit in new.units.items():
        if name in accepted.units:
            if unit.code.strip() != accepted.units[name].code.strip():
                notes.append(f"{name}: kept the accepted version")
            continue
        units.append(unit.code)
    return _join_blocks(header + units), notes


def unit_at_line(file: TestFile, line: int) -> str | None:
    for name, unit in file.units.items():
        if unit.start <= line <= unit.end:
            return name
    return None


# --------------------------------------------------------------------------- expectations (bug-locking check)
def _parametrize_rows(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[ast.Call | None, list[dict]]:
    """The first @pytest.mark.parametrize decorator and its rows as {argname: literal} (rows that are not plain
    literals are kept as empty dicts so row indices stay aligned)."""
    for d in fn.decorator_list:
        if isinstance(d, ast.Call) and ast.unparse(d.func).endswith("parametrize") and len(d.args) >= 2:
            try:
                names = ast.literal_eval(d.args[0])
            except ValueError:
                return d, []
            names = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
            if not isinstance(d.args[1], ast.List | ast.Tuple):
                return d, []
            rows = []
            for elt in d.args[1].elts:
                try:
                    value = ast.literal_eval(elt)
                except ValueError:
                    rows.append({})
                    continue
                values = value if len(names) > 1 else (value,)
                rows.append(dict(zip(names, values, strict=False)) if isinstance(values, tuple | list) else {})
            return d, rows
    return None, []


def _literal_text(node: ast.AST, env: dict) -> str | None:
    """Source of `node` with parameter names substituted, if the result is fully literal; else None."""
    class Sub(ast.NodeTransformer):
        def visit_Name(self, n: ast.Name):
            return ast.copy_location(ast.Constant(env[n.id]), n) if n.id in env else n

    new = Sub().visit(ast.parse(ast.unparse(node), mode="eval").body)
    try:
        if isinstance(new, ast.Call):
            for a in [*new.args, *(k.value for k in new.keywords)]:
                ast.literal_eval(a)
        else:
            ast.literal_eval(new)
    except ValueError:
        return None
    return ast.unparse(new)


def expectations(code: str, unit: str, func: str) -> list[tuple[int | None, str, str]]:
    """(parametrize row or None, literal call of `func`, expected result) for every simple check in a test:
    `assert func(...) == X`, `assert func(...) is X` (either side), and `with pytest.raises(E): func(...)`."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == unit),
              None)
    if fn is None:
        return []
    _dec, rows = _parametrize_rows(fn)
    envs: list[tuple[int | None, dict]] = list(enumerate(rows)) if rows else [(None, {})]
    out: list[tuple[int | None, str, str]] = []

    def is_target(n: ast.AST) -> bool:
        return isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] == func

    for row, env in envs:
        for node in ast.walk(fn):
            if isinstance(node, ast.Assert) and isinstance(node.test, ast.Compare) and len(node.test.ops) == 1 \
                    and isinstance(node.test.ops[0], ast.Eq | ast.Is):
                left, right = node.test.left, node.test.comparators[0]
                call, other = (left, right) if is_target(left) else ((right, left) if is_target(right) else (None,
                                                                                                             None))
                if call is not None:
                    c, v = _literal_text(call, env), _literal_text(other, env)
                    if c and v:
                        try:  # the expected side must be a real literal (`Decimal('40')` is a call: skip it)
                            out.append((row, c, repr(ast.literal_eval(v))))
                        except (ValueError, SyntaxError):
                            continue
            elif isinstance(node, ast.With | ast.AsyncWith):
                for item in node.items:
                    ctx = item.context_expr
                    if isinstance(ctx, ast.Call) and ast.unparse(ctx.func).endswith("raises") and ctx.args:
                        for stmt in node.body:
                            for sub in ast.walk(stmt):
                                c = _literal_text(sub, env) if is_target(sub) else None
                                if c:
                                    out.append((row, c, f"raises {ast.unparse(ctx.args[0])}"))
    return out


def drop_param_rows(code: str, unit: str, drop: set[int]) -> str | None:
    """The test with the given parametrize rows (and their ids) removed; None if nothing would be left."""
    tree = ast.parse(code)
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == unit),
              None)
    if fn is None:
        return None
    dec, rows = _parametrize_rows(fn)
    if dec is None or not rows or len(drop) >= len(rows):
        return None
    lines = code.splitlines()
    seg_start, seg_end = (dec.lineno, dec.col_offset), (dec.end_lineno, dec.end_col_offset)
    values = dec.args[1]
    values.elts = [e for i, e in enumerate(values.elts) if i not in drop]  # type: ignore[union-attr]
    for kw in dec.keywords:
        if kw.arg == "ids" and isinstance(kw.value, ast.List | ast.Tuple) and len(kw.value.elts) == len(rows):
            kw.value.elts = [e for i, e in enumerate(kw.value.elts) if i not in drop]
    new_dec = ast.unparse(dec)
    before = "\n".join(lines[:seg_start[0] - 1] + [lines[seg_start[0] - 1][:seg_start[1]]])
    after = lines[seg_end[0] - 1][seg_end[1]:]
    rest = "\n".join(lines[seg_end[0]:])
    return f"{before}{new_dec}{after}\n{rest}".lstrip("\n") + ("\n" if code.endswith("\n") else "")


# --------------------------------------------------------------------------- spec probes built from a passing test
def _is_call(node: ast.AST | None, want: str) -> bool:
    return isinstance(node, ast.Call) and ast.dump(node) == want


def _holds_call(stmt: ast.stmt, want: str) -> bool:
    """`stmt` makes the call directly: `call`, `x = call`, `assert call == ...`, or `with pytest.raises(...): call`."""
    if isinstance(stmt, ast.Expr | ast.Assign | ast.AnnAssign):
        return _is_call(stmt.value, want)
    if isinstance(stmt, ast.Assert):
        test = stmt.test
        return _is_call(test, want) or (isinstance(test, ast.Compare) and _is_call(test.left, want))
    if isinstance(stmt, ast.With) and len(stmt.body) == 1:
        raises = all(isinstance(i.context_expr, ast.Call) and ast.unparse(i.context_expr.func).endswith("raises")
                     for i in stmt.items)
        return raises and _holds_call(stmt.body[0], want)
    return False


def spec_probe_from_test(test: TestFile, unit: str, func: str, call: str, expected: str,
                         raises: bool) -> str | None:
    """A probe for a spec contradiction whose call needs the test's own setup (fixtures, a connection, objects).

    The probe is the passing test itself, cut at the statement that makes `call` and with that statement replaced by
    the documented expectation: `assert call == expected`, or `with pytest.raises(expected): call`. Everything
    before that statement already ran green, so a failing probe means the call itself breaks the documentation.
    Only literal expectations and exception names the file already imports are accepted; the call must appear
    verbatim in the test. Returns a standalone file (the test file's header + `test_spec_probe`), or None.
    """
    if unit not in test.units:
        return None
    try:
        wanted = ast.parse(call.strip(), mode="eval").body
        fn = ast.parse(test.units[unit].code).body[0]
    except (SyntaxError, IndexError):
        return None
    if not isinstance(wanted, ast.Call) or ast.unparse(wanted.func).split(".")[-1] != func \
            or not isinstance(fn, ast.FunctionDef) \
            or any("parametrize" in ast.unparse(d) for d in fn.decorator_list):
        return None
    want = ast.dump(wanted)
    index = next((i for i, stmt in enumerate(fn.body) if _holds_call(stmt, want)), None)
    if index is None:
        return None
    header = test.header_code()
    if raises:
        name = expected.strip()
        known = {n for stmt in _safe_body(header) for n in _defined(ast.unparse(stmt))[0]}
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) or \
                not (name.split(".")[0] in known or hasattr(builtins, name)):
            return None   # an exception the file cannot name would fail the probe for the wrong reason
        check = f"with pytest.raises({name}):\n    {ast.unparse(wanted)}"
    else:
        try:
            value = ast.literal_eval(expected.strip())
        except (ValueError, SyntaxError):
            return None
        check = f"assert {ast.unparse(wanted)} == {value!r}"
    fn.body = fn.body[:index] + ast.parse(check).body
    fn.name = "test_spec_probe"
    prefix = "import pytest\n" if raises and not re.search(r"^import pytest$", header, re.M) else ""
    return f"{prefix}{header}\n\n\n{ast.unparse(fn)}\n"


def _safe_body(code: str) -> list[ast.stmt]:
    try:
        return ast.parse(code).body
    except SyntaxError:
        return []
