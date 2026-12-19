"""Integration signals: what outside its own module a function talks to (Phase 9, integration-test writer).

A function is an integration target when it uses a database, calls an HTTP service, or calls code in other modules
of the repo. Unit tests isolate such a function from its collaborators; integration tests run it together with them
(a real database, the real repo modules) and fake only what lies outside the repo (HTTP services, the clock).

Signals (sorted, as strings):
  `sqlite`, `postgres`, `mysql`, `mongodb`, `redis`  a database driver it uses
  `database`                                        DB-API calls on a connection it receives (`conn.execute(...)`)
  `http`                                            an HTTP client library it uses
  `module:<pkg.mod>`                                a repo module (other than its own) whose code it calls
"""

from __future__ import annotations

import ast

from ..domain.models import FunctionInfo

DB_MODULES = {"sqlite3": "sqlite", "psycopg": "postgres", "psycopg2": "postgres", "asyncpg": "postgres",
              "pg8000": "postgres", "pymysql": "mysql", "MySQLdb": "mysql", "pymongo": "mongodb", "redis": "redis",
              "sqlalchemy": "database", "peewee": "database"}
HTTP_MODULES = ("requests", "httpx", "urllib.request", "urllib3", "aiohttp", "http.client")
DB_METHODS = {"execute", "executemany", "executescript", "cursor", "commit", "rollback", "fetchone", "fetchall",
              "fetchmany"}
SERVICES = {"postgres"}  # signals that need a service the platform starts (a PostgreSQL container)


def _absolute(module: str | None, file: str, level: int, name: str | None) -> str:
    """Resolve `from <dots><name> import ...` inside `module`."""
    if level == 0 or module is None:
        return name or ""
    parts = module.split(".")
    if not file.endswith("__init__.py"):  # `module` names the file; its package is one level up
        parts = parts[:-1]
    base = parts[:len(parts) - (level - 1)] if level > 1 else parts
    return ".".join([*base, *([name] if name else [])])


def _imports(tree: ast.Module, module: str | None, file: str) -> dict[str, str]:
    """Local name -> dotted path it refers to (`get` -> `requests.get`, `catalog` -> `shop.catalog`)."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
                else:
                    out[a.name.split(".")[0]] = a.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            base = _absolute(module, file, node.level, node.module)
            for a in node.names:
                out[a.asname or a.name] = f"{base}.{a.name}" if base else a.name
    return out


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return ".".join([node.id, *reversed(parts)])
    return None


def _function_node(tree: ast.Module, fn: FunctionInfo) -> ast.AST | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == fn.name and \
                fn.lineno <= node.lineno <= fn.end_lineno:
            return node
    return None


def integration_signals(source: str, fn: FunctionInfo, repo_modules: set[str]) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    node = _function_node(tree, fn)
    if node is None:
        return []
    imports = _imports(tree, fn.module, fn.file)
    signals: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr in DB_METHODS:
            signals.add("database")
        if not isinstance(sub, ast.Attribute | ast.Name) or not isinstance(getattr(sub, "ctx", None), ast.Load):
            continue
        dotted = _dotted(sub)
        if not dotted:
            continue
        head, _, rest = dotted.partition(".")
        if head not in imports:
            continue
        full = imports[head] + (f".{rest}" if rest else "")
        root = full.split(".")[0]
        if root in DB_MODULES:
            signals.add(DB_MODULES[root])
        elif any(full == m or full.startswith(m + ".") for m in HTTP_MODULES):
            signals.add("http")
        else:
            owner = max((m for m in repo_modules if full == m or full.startswith(m + ".")), key=len, default=None)
            if owner and owner != fn.module:
                signals.add(f"module:{owner}")
    if signals & {"sqlite", "postgres", "mysql", "mongodb", "redis"}:
        signals.discard("database")  # the specific driver says more
    return sorted(signals)


def needs_services(signals: list[str]) -> set[str]:
    return set(signals) & SERVICES


def describe(signals: list[str]) -> str:
    """`database (sqlite), HTTP, calls shop.catalog` for reasons and reports."""
    dbs = [s for s in signals if s in DB_MODULES.values() or s == "database"]
    parts = [f"database ({', '.join(d for d in dbs if d != 'database')})" if any(d != "database" for d in dbs)
             else "database"] if dbs else []
    if "http" in signals:
        parts.append("HTTP")
    mods = [s.split(":", 1)[1] for s in signals if s.startswith("module:")]
    if mods:
        parts.append("calls " + ", ".join(mods))
    return ", ".join(parts)


# calls that open a database or create its schema: a repo function making one is the repo's own setup code
SETUP_CALLS = {"connect", "create_engine", "create_async_engine", "create_all", "executescript", "create_pool"}


def is_database(signals: list[str]) -> bool:
    return any(s in DB_MODULES.values() or s == "database" for s in signals)


def setup_helpers(repo_sources: dict[str, str], module_of) -> list[tuple[str, str, str]]:
    """Top-level repo functions that open a database connection or create the schema, as (module, name, source).

    Integration tests should set up the database through these: they create the tables and set the connection
    options (row factory, foreign keys, ...) the code relies on, which a raw `sqlite3.connect` in a test misses.
    `module_of(path)` gives a file's import path, or None.
    """
    found = []
    for path, src in sorted(repo_sources.items()):
        mod = module_of(path)
        if not mod:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name.startswith("_"):
                continue
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call):
                    dotted = _dotted(sub.func) or ""
                    last, root = dotted.rsplit(".", 1)[-1], dotted.split(".", 1)[0]
                    if last in SETUP_CALLS and (root in DB_MODULES or last != "connect"):
                        found.append((mod, node.name, ast.get_source_segment(src, node) or ""))
                        break
    return found
