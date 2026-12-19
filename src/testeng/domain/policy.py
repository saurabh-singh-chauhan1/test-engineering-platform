"""Static side-effect policy for generated tests (the "Clean" gate, before anything runs).

Unit tests must not touch the network, spawn processes, sleep, change the environment or write outside pytest's
`tmp_path`. These checks run on the AST; the sandbox enforces the same rules at run time (no network, a socket and
subprocess guard), so a test that slips past one layer is stopped by the other.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

BANNED_MODULES = {
    "socket": "opens network connections", "requests": "makes HTTP requests", "httpx": "makes HTTP requests",
    "urllib.request": "makes HTTP requests", "http.client": "makes HTTP requests", "aiohttp": "makes HTTP requests",
    "subprocess": "starts processes", "multiprocessing": "starts processes", "ftplib": "uses the network",
    "smtplib": "sends email", "telnetlib": "uses the network", "webbrowser": "opens a browser",
}
BANNED_CALLS = {
    "os.system": "runs a shell command", "os.popen": "runs a shell command", "os.remove": "deletes files",
    "os.unlink": "deletes files", "os.rmdir": "deletes folders", "os.removedirs": "deletes folders",
    "shutil.rmtree": "deletes folders", "shutil.move": "moves files", "os.rename": "renames files",
    "os.chdir": "changes the working directory (use monkeypatch.chdir)", "os.kill": "kills processes",
    "os.putenv": "changes the environment (use monkeypatch.setenv)", "eval": "uses eval", "exec": "uses exec",
    "input": "reads from stdin", "breakpoint": "starts a debugger", "sys.exit": "exits the interpreter",
    "time.sleep": "sleeps (slow and a common flakiness cause)", "asyncio.sleep": "sleeps",
}
_WRITE_METHODS = {"write_text", "write_bytes", "unlink", "rmdir", "mkdir", "touch", "rename", "symlink_to",
                  "hardlink_to", "chmod"}
_TMP_NAMES = {"tmp_path", "tmpdir", "tmp_path_factory", "tmpdir_factory"}


@dataclass(frozen=True)
class Violation:
    unit: str      # test function name, or "<module>" for top-level code
    message: str


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


HTTP_CLIENTS = {"requests", "httpx", "urllib.request", "http.client", "aiohttp"}


def check_policy(code: str, *, integration: bool = False) -> list[Violation]:
    """`integration=True`: HTTP client libraries may be imported, so a test can replace their functions with fakes
    (`monkeypatch.setattr(requests, "get", fake)`). Real connections are still impossible: the runtime guard and the
    sandbox's network both stop them."""
    tree = ast.parse(code)
    out: list[Violation] = []
    allowed = HTTP_CLIENTS if integration else set()

    def check_module(name: str, unit: str) -> None:
        if not any(name == m or name.startswith(m + ".") for m in allowed):
            _check_module(name, unit, out)

    def scan(scope: ast.AST, unit: str) -> None:
        tainted = set(_TMP_NAMES)  # names that hold a path under tmp_path
        for node in ast.walk(scope):
            if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None and _names(node.value) & tainted:
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    tainted |= _names(t)
            if isinstance(node, ast.With):
                for item in node.items:
                    if item.optional_vars is not None and _names(item.context_expr) & tainted:
                        tainted |= _names(item.optional_vars)
        for node in ast.walk(scope):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    check_module(alias.name, unit)
            elif isinstance(node, ast.ImportFrom) and node.module:
                check_module(node.module, unit)
                for alias in node.names:
                    check_module(f"{node.module}.{alias.name}", unit)
            elif isinstance(node, ast.Call):
                fn = ast.unparse(node.func)
                if fn in BANNED_CALLS:
                    out.append(Violation(unit, f"{fn}() {BANNED_CALLS[fn]}"))
                elif fn == "open" and _writes(node) and not (_names(node.args[0]) & tainted if node.args else False):
                    out.append(Violation(unit, "open() for writing outside tmp_path"))
                elif isinstance(node.func, ast.Attribute) and node.func.attr in _WRITE_METHODS:
                    if not (_names(node.func.value) & tainted):
                        out.append(Violation(unit, f".{node.func.attr}() outside tmp_path"))
            elif isinstance(node, ast.Assign | ast.AugAssign | ast.Delete):
                targets = node.targets if isinstance(node, ast.Assign | ast.Delete) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Subscript) and ast.unparse(t.value) == "os.environ":
                        out.append(Violation(unit, "changes os.environ (use monkeypatch.setenv)"))

    module_level = ast.Module(body=[n for n in tree.body if not _is_test(n)], type_ignores=[])
    scan(module_level, "<module>")
    for node in tree.body:
        if _is_test(node):
            scan(node, node.name)  # type: ignore[attr-defined]
    seen: set[Violation] = set()
    return [v for v in out if not (v in seen or seen.add(v))]


def _is_test(node: ast.stmt) -> bool:
    return isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test")


def _check_module(name: str, unit: str, out: list[Violation]) -> None:
    for banned, why in BANNED_MODULES.items():
        if name == banned or name.startswith(banned + "."):
            out.append(Violation(unit, f"imports {name}, which {why}"))
            return


def _writes(call: ast.Call) -> bool:
    mode = None
    if len(call.args) > 1 and isinstance(call.args[1], ast.Constant):
        mode = call.args[1].value
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            mode = kw.value.value
    return isinstance(mode, str) and any(c in mode for c in "wax+")
