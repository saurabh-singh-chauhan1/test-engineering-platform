"""Context Builder: everything a test writer needs to know about one target function, from static analysis.

Phase 1-2 context is built with `ast` (no index needed): the function with line numbers, the module's imports and
constants, the class outline for methods, the same-module helpers it calls, real call sites elsewhere in the repo,
and existing tests that already exercise it (as style examples). Phase 3 adds tree-sitter chunks, a call graph and
hybrid retrieval over tests, docs and bug history.
"""

from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass, field

from ..analysis.functions import callers_of, class_outline, module_header, source_of
from ..analysis.integration import is_database, setup_helpers
from ..analysis.repo import module_name
from ..domain.models import Mutant, Target
from ..rag import Retrieved


@dataclass
class TestContext:
    __test__ = False  # not a pytest test class

    target: Target
    import_line: str
    test_path: str
    function_source: str          # numbered lines
    module_header: str
    class_outline: str = ""
    helpers: list[str] = field(default_factory=list)
    callers: list[str] = field(default_factory=list)
    style_examples: list[str] = field(default_factory=list)
    uncovered_lines: list[int] = field(default_factory=list)
    uncovered_branches: list[str] = field(default_factory=list)
    surviving_mutants: list[Mutant] = field(default_factory=list)
    current_file: str = ""        # tests already accepted for this target (later rounds)
    bug_history: list[str] = field(default_factory=list)
    docs: list[str] = field(default_factory=list)
    kind: str = "unit"            # unit | integration
    resources: list[str] = field(default_factory=list)  # integration: what the sandbox provides (databases...)


def numbered(source: str, start: int, end: int) -> str:
    lines = source.splitlines()
    return "\n".join(f"{n:>4} | {lines[n - 1]}" for n in range(start, min(end, len(lines)) + 1))


def _called_names(func_src: str) -> set[str]:
    try:
        tree = ast.parse(textwrap.dedent(func_src))
    except SyntaxError:
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            names.add(f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else ""))
    return names - {""}


def _referenced_names(func_src: str) -> set[str]:
    """Every name the function uses, called or not (a default argument `rates_source=fetch_rates` is a collaborator
    too: often the very one an integration test has to fake)."""
    try:
        tree = ast.parse(textwrap.dedent(func_src))
    except SyntaxError:
        return set()
    # plain names, and `module.func` (not `conn.execute` or `self.x`: method names would match unrelated functions)
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
        {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
         and n.value.id != "self" and n.value.id[:1].islower() and n.value.id not in _locals(tree)}


def _locals(tree: ast.AST) -> set[str]:
    """Parameters and assigned names: `conn.execute` is a method call on a local, not a repo function."""
    names = {a.arg for n in ast.walk(tree) if isinstance(n, ast.arguments)
             for a in [*n.posonlyargs, *n.args, *n.kwonlyargs]}
    return names | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}


def _def_name(chunk: str) -> str:
    for line in chunk.splitlines():
        m = re.match(r"\s*(?:async\s+)?(?:def|class)\s+(\w+)", line)
        if m:
            return m.group(1)
    return chunk[:80]


def _helper_summaries(module_src: str, called: set[str], skip: str) -> list[str]:
    tree = ast.parse(module_src)
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in called and node.name != skip:
            seg = source_of(module_src, node)
            out.append(seg if len(seg) < 1500 else seg[:1500] + "\n    ...")
    return out[:4]


def _collaborators(repo_sources: dict[str, str], called: set[str], own_file: str, limit: int = 4) -> list[str]:
    """Functions the target calls that are defined in OTHER repo modules (integration context without the index)."""
    out = []
    for path, src in repo_sources.items():
        if path == own_file:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name in called:
                out.append(f"# {path}\n{_cap(source_of(src, node))}")
    return out[:limit]


def resources_for(signals: list[str], services: dict[str, str],
                  setup: list[tuple[str, str, str]] | None = None) -> list[str]:
    """What an integration test may use, told to the writer. `setup`: the repo's database setup helpers."""
    out = ["`testeng_sqlite_path` / `testeng_sqlite_url` fixtures: a fresh SQLite database file per test "
           "(path, or SQLAlchemy URL). Create the schema with the repo's own setup code."]
    if setup:
        calls = ", ".join(f"`{name}` (`from {mod} import {name}`)" for mod, name, _ in setup[:3])
        out.append(f"Open and set up the database ONLY through the repo's own setup code: {calls}; its source is "
                   "under HELPERS. It creates the tables and sets the connection options the code relies on: do not "
                   "open a raw connection or write your own CREATE TABLE.")
    if "TESTENG_POSTGRES_DSN" in services:
        out.append("`testeng_postgres_dsn` fixture: DSN (postgresql://user:password@host:port/name) of a fresh, empty "
                   "PostgreSQL database per test, dropped afterwards. For SQLAlchemy use "
                   "`testeng_postgres_dsn.replace('postgresql://', 'postgresql+psycopg://', 1)`.")
    elif "postgres" in signals:
        out.append("No PostgreSQL server is available in this run: do not write tests that need one.")
    out.append("No network: replace HTTP calls with fakes using `monkeypatch` (patch the function the code calls, "
               "or pass a fake where the code accepts one). A real connection fails the test.")
    return out


def _test_source(sources: dict[str, str], nodeid: str) -> str:
    file, _, rest = nodeid.partition("::")
    name = rest.split("::")[-1].split("[")[0]
    src = sources.get(file)
    if not src:
        return ""
    for node in ast.parse(src).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            return f"# {file}\n" + source_of(src, node)
    return ""


def build_context(target: Target, *, module_source: str, repo_sources: dict[str, str], test_sources: dict[str, str],
                  test_path: str, uncovered: set[str], mutants: list[Mutant], current_file: str = "",
                  retrieved: Retrieved | None = None, kind: str = "unit",
                  services: dict[str, str] | None = None) -> TestContext:
    """`retrieved` (Phase 3 code index) replaces the AST fallbacks with call-graph neighbours, similar tests,
    bug history and docs."""
    fn = target.function
    import_name = fn.class_name or fn.name
    func_src = numbered(module_source, fn.lineno, fn.end_lineno)
    plain = "\n".join(module_source.splitlines()[fn.lineno - 1:fn.end_lineno])
    style = [s for s in (_test_source(test_sources, t) for t in target.covering_tests[:3]) if s]
    if not style:  # no test covers it: show the repo's style from the closest test module
        stem = fn.file.rsplit("/", 1)[-1].removesuffix(".py")
        for path, src in test_sources.items():
            if path.rsplit("/", 1)[-1] in (f"test_{stem}.py", f"{stem}_test.py"):
                style.append(f"# {path}\n{src[:2500]}")
                break
    called = _called_names(plain)
    helpers = _helper_summaries(module_source, called, fn.name)
    collaborators = _collaborators(repo_sources, _referenced_names(plain), fn.file, limit=6) \
        if kind == "integration" else []  # the code it works with in other modules: tests exercise it for real
    setup = setup_helpers(repo_sources, _module_of(fn.file, fn.module)) \
        if kind == "integration" and is_database(target.signals) else []
    if setup:  # how to build the database the code expects comes first
        collaborators = [f"# {mod}\n{_cap(src)}" for mod, _, src in setup[:2]] + collaborators
    if collaborators:
        helpers = _unique(collaborators + helpers)[:6]
    callers = callers_of(fn.name, repo_sources, limit=2)
    bugs: list[str] = []
    docs: list[str] = []
    if retrieved is not None:
        style = (style + [f"# {c.file}\n{c.text}" for c in retrieved.tests])[:3]
        if retrieved.callees:
            graph = [f"# {c.file}\n{_cap(c.text)}" for c in retrieved.callees]
            helpers = graph if kind == "unit" else _unique(collaborators + graph + helpers)[:6]
        if retrieved.callers:
            callers = [f"# {c.file}\n{_cap(c.text)}" for c in retrieved.callers]
        bugs = [_cap(c.text) for c in retrieved.bugs]
        docs = [f"# {c.file}: {c.name}\n{_cap(c.text)}" for c in retrieved.docs]
    lines = sorted({int(i.rsplit("|", 1)[1]) for i in uncovered if i.startswith("L|")})
    branches = sorted({i.rsplit("|", 1)[1] for i in uncovered if i.startswith("B|")})
    return TestContext(
        target=target,
        import_line=f"from {fn.module} import {import_name}",
        test_path=test_path,
        function_source=func_src,
        module_header=module_header(module_source),
        class_outline=class_outline(module_source, fn.class_name) if fn.class_name else "",
        helpers=helpers,
        callers=callers,
        style_examples=style[:3],
        uncovered_lines=lines,
        uncovered_branches=branches,
        surviving_mutants=mutants,
        current_file=current_file,
        bug_history=bugs,
        docs=docs,
        kind=kind,
        resources=resources_for(target.signals, services or {}, setup) if kind == "integration" else [],
    )


def _module_of(file: str, module: str):
    """`path -> import path` for the repo's other files, from the target's own file and module."""
    stem = module.replace(".", "/")
    for suffix in (f"{stem}.py", f"{stem}/__init__.py"):
        if file == suffix or file.endswith("/" + suffix):
            root = file[: -len(suffix)].rstrip("/") or "."
            return lambda path: module_name(path, [root])
    return lambda path: None


def _unique(chunks: list[str]) -> list[str]:
    """One chunk per function (the call graph and the AST may both find it)."""
    seen: set[str] = set()
    return [c for c in chunks if not (_def_name(c) in seen or seen.add(_def_name(c)))]


def _cap(text: str, limit: int = 1500) -> str:
    return text if len(text) <= limit else text[:limit] + "\n..."
