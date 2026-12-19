"""Generated Jest files as units: split a file into its top-level tests, rebuild it from the ones kept, and run the
static gates (policy) on each test.

A unit is one top-level `test(...)` / `it(...)` call, or a `test.each(...)(...)` table (one unit, several Jest
results). A `describe` block that holds only tests is flattened into top-level tests named "<describe> <test>", which
is the name Jest reports for them anyway. Everything else at the top level (imports, helpers, hooks) is the preamble.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import tree_sitter as ts

from .analysis import parse, text

TEST_FNS = {"test", "it"}
FOCUS_OR_SKIP = re.compile(r"\b(?:(?:test|it|describe)\.(?:only|skip|todo|failing)|x(?:it|test|describe)|"
                           r"f(?:it|describe))\b")
# Node built-ins and packages that reach outside the process. A unit test needs none of them.
BANNED_MODULES = {"child_process", "cluster", "worker_threads", "net", "dgram", "tls", "http", "https", "http2",
                  "dns", "fs", "fs/promises", "inspector", "vm", "axios", "node-fetch", "got", "undici", "ws"}
_IMPORT_RE = re.compile(r"""(?:from\s+|require\(\s*|import\(\s*|jest\.(?:mock|requireActual)\(\s*)['"]([^'"]+)['"]""")
_RISKY = [
    (re.compile(r"\bfetch\s*\("), "calls fetch (network)"),
    (re.compile(r"\bprocess\.(?:exit|kill|chdir)\b"), "changes the test process (process.exit/kill/chdir)"),
    (re.compile(r"\beval\s*\(|\bnew\s+Function\s*\("), "evaluates code from strings"),
    (re.compile(r"\bMath\.random\s*\("), "uses Math.random (non-deterministic): use fixed inputs"),
]
_TIMERS = re.compile(r"\bset(?:Timeout|Interval|Immediate)\s*\(")
_REAL_CLOCK = re.compile(r"\bDate\.now\s*\(|\bnew\s+Date\s*\(\s*\)")
_FAKE_TIMERS = re.compile(r"\bjest\.useFakeTimers\s*\(")
_EACH_PLACEHOLDER = re.compile(r"%[sdifjopc#%]|\$[A-Za-z_][\w.]*")


@dataclass
class JsTestFile:
    preamble: list[str] = field(default_factory=list)       # top-level statements that are not tests
    tests: dict[str, str] = field(default_factory=dict)     # unit name -> source of the test call statement
    each: set[str] = field(default_factory=set)             # units that are test.each tables (name is a template)
    issues: list[str] = field(default_factory=list)         # file-level problems (syntax errors, duplicates)

    def render(self, names: list[str] | None = None, *, prune: bool = False) -> str:
        keep = [n for n in self.tests if names is None or n in names]
        tests = [self.tests[n] for n in keep]
        preamble = prune_preamble(self.preamble, tests) if prune else self.preamble
        return "\n\n".join(p.rstrip() for p in [*preamble, *tests]) + "\n"


_DECL = re.compile(r"^(?:export\s+)?(?:const|let|var|function|class)\s+([A-Za-z_$][\w$]*)")


def prune_preamble(preamble: list[str], tests: list[str]) -> list[str]:
    """Drop top-level declarations nothing kept uses (a helper only a rejected test needed). Imports and other
    statements stay; a declaration used by another kept declaration stays too."""
    kept = list(preamble)
    while True:
        body = "\n".join(tests + kept)
        drop = None
        for stmt in kept:
            m = _DECL.match(stmt.lstrip())
            if m and len(re.findall(rf"(?<![\w$.]){re.escape(m.group(1))}(?![\w$])", body)) <= 1:
                drop = stmt
                break
        if drop is None:
            return kept
        kept.remove(drop)


def _string_value(node: ts.Node, src: bytes) -> str | None:
    if node.type == "string":
        return text(node, src)[1:-1]
    if node.type == "template_string" and not any(c.type == "template_substitution" for c in node.named_children):
        return text(node, src)[1:-1]
    return None


def _test_call(stmt: ts.Node, src: bytes) -> tuple[str, ts.Node, bool] | None:
    """(callee root, the call node whose first argument is the title, is .each) for a test-like statement."""
    if stmt.type != "expression_statement" or not stmt.named_children:
        return None
    call = stmt.named_children[0]
    if call.type != "call_expression":
        return None
    fn = call.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        return text(fn, src), call, False
    if fn.type == "member_expression":                      # test.only(...), it.skip(...)
        obj = fn.child_by_field_name("object")
        return (text(obj, src) if obj is not None else ""), call, False
    if fn.type == "call_expression":                        # test.each(table)(title, fn)
        inner = fn.child_by_field_name("function")
        if inner is not None and inner.type == "member_expression" and text(inner, src).endswith(".each"):
            obj = inner.child_by_field_name("object")
            return (text(obj, src) if obj is not None else ""), call, True
    return None


def _title(call: ts.Node, src: bytes) -> tuple[str | None, ts.Node | None]:
    args = call.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    return (_string_value(first, src) if first is not None else None), first


def _flatten(describe_stmt: ts.Node, call: ts.Node, src: bytes, ext: str,
             out: JsTestFile) -> bool:
    """Flatten `describe("X", () => { test("a", ...) })` into `test("X a", ...)`. False if it holds anything else."""
    prefix, _ = _title(call, src)
    args = call.child_by_field_name("arguments")
    body_fn = args.named_children[1] if args is not None and len(args.named_children) > 1 else None
    body = body_fn.child_by_field_name("body") if body_fn is not None else None
    if prefix is None or body is None or body.type != "statement_block":
        return False
    inner = [s for s in body.named_children if s.type != "comment"]
    found = [_test_call(s, src) for s in inner]
    if not inner or any(f is None or f[0] not in TEST_FNS for f in found):
        return False
    for stmt, f in zip(inner, found, strict=True):
        assert f is not None
        _, tcall, is_each = f
        title, node = _title(tcall, src)
        if title is None or node is None:
            return False
        code = text(stmt, src)
        rel = node.start_byte - stmt.start_byte
        quoted = text(node, src)
        q = quoted[0]
        renamed = f"{q}{prefix} {title}{q}"
        code = code[:rel] + renamed + code[rel + len(quoted):]
        _add(out, f"{prefix} {title}", _dedent(code), is_each)
    return True


def _dedent(code: str) -> str:
    lines = code.splitlines()
    rest = [ln for ln in lines[1:] if ln.strip()]
    pad = min((len(ln) - len(ln.lstrip()) for ln in rest), default=0)
    # the first line was cut at the statement start (no indent); the others carry the describe's indentation
    return "\n".join([lines[0], *(ln[pad:] if ln[:pad].strip() == "" else ln for ln in lines[1:])])


def _add(out: JsTestFile, name: str, code: str, is_each: bool) -> None:
    if name in out.tests:
        out.issues.append(f"two tests are named '{name}': give every test a unique name")
        return
    out.tests[name] = code
    if is_each:
        out.each.add(name)


def parse_test_file(code: str, ext: str = ".ts") -> JsTestFile:
    src = code.encode("utf-8")
    tree = parse(code, ext)
    out = JsTestFile()
    if tree.root_node.has_error:
        line = _first_error_line(tree.root_node)
        out.issues.append(f"syntax error near line {line}: the file does not parse")
    for stmt in tree.root_node.named_children:
        found = _test_call(stmt, src)
        if found and found[0] in TEST_FNS:
            title, _ = _title(found[1], src)
            if title is None:
                out.issues.append(f"test at line {stmt.start_point[0] + 1} has no plain string title")
                continue
            _add(out, title, text(stmt, src), found[2])
        elif found and found[0] == "describe":
            if not _flatten(stmt, found[1], src, ext, out):
                out.issues.append(f"describe block at line {stmt.start_point[0] + 1} holds hooks or nested blocks: "
                                  "write top-level test() calls only")
        else:
            out.preamble.append(text(stmt, src))
    return out


def _first_error_line(node: ts.Node) -> int:
    stack = [node]
    while stack:
        n = stack.pop(0)
        if n.type == "ERROR" or n.is_missing:
            return n.start_point[0] + 1
        stack.extend(n.children)
    return 1


def count_expects(code: str) -> int:
    return len(re.findall(r"\bexpect\s*\(", code))


def unit_of(full_name: str, f: JsTestFile) -> str | None:
    """Unit name for a Jest result's fullName (exact, or matching a test.each title template)."""
    if full_name in f.tests:
        return full_name
    for name in f.each:
        pattern = "^" + "".join(".+?" if _EACH_PLACEHOLDER.fullmatch(tok) else re.escape(tok)
                                for tok in re.split(f"({_EACH_PLACEHOLDER.pattern})", name) if tok) + "$"
        if re.match(pattern, full_name, re.S):
            return name
    return None


def check_policy(f: JsTestFile, *, module_paths: set[str]) -> dict[str, list[str]]:
    """Static gate. Returns unit -> problems (key "" for the preamble). `module_paths`: specifiers that resolve to
    the code under test; mocking them would test the mock instead of the code."""
    problems: dict[str, list[str]] = {}
    preamble = "\n".join(f.preamble)
    fake_timers = bool(_FAKE_TIMERS.search(preamble))

    def scan(code: str) -> list[str]:
        found = []
        for spec in _IMPORT_RE.findall(code):
            base = spec.removeprefix("node:")
            if base in BANNED_MODULES or base.split("/")[0] in BANNED_MODULES:
                found.append(f"uses '{spec}' (no network, processes or file system in unit tests)")
        for m in re.finditer(r"""jest\.mock\(\s*['"]([^'"]+)['"]""", code):
            if m.group(1) in module_paths:
                found.append(f"mocks the code under test ('{m.group(1)}'): test the real code")
        for pattern, why in _RISKY:
            if pattern.search(code):
                found.append(why)
        uses_fake = fake_timers or bool(_FAKE_TIMERS.search(code))
        if _TIMERS.search(code) and not uses_fake:
            found.append("uses real timers: call jest.useFakeTimers() or avoid timers")
        if _REAL_CLOCK.search(code) and not uses_fake:
            found.append("reads the real clock (Date.now / new Date()): use fixed dates or fake timers")
        if FOCUS_OR_SKIP.search(code):
            found.append("uses .only/.skip/.todo/.failing or x/f-prefixed tests")
        return found

    if issues := scan(preamble):
        problems[""] = issues
    for name, code in f.tests.items():
        issues = scan(code)
        if count_expects(code) == 0:
            issues.append("has no expect(...) assertion")
        if re.search(r"expect\(\s*(?:true|false|\d+|'[^']*'|\"[^\"]*\")\s*\)\s*\.", code):
            issues.append("asserts a constant")
        if issues:
            problems[name] = issues
    return problems
