"""Find every function and method in a Python file, with its complexity, docstring and signature (stdlib `ast`)."""

from __future__ import annotations

import ast
import textwrap

from ..domain.models import FunctionInfo

_BRANCHES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp, ast.Assert, ast.With,
             ast.AsyncWith)


def cyclomatic_complexity(func: ast.AST) -> int:
    """McCabe complexity: 1 + decision points (branches, boolean operators, comprehension ifs, match cases)."""
    n = 1
    for node in ast.walk(func):
        if node is not func and isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        if isinstance(node, _BRANCHES) and not isinstance(node, ast.With | ast.AsyncWith):
            n += 1
        elif isinstance(node, ast.BoolOp):
            n += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            n += len(node.ifs)
        elif isinstance(node, ast.match_case):
            n += 1
    return n


def _statements(func: ast.AST) -> int:
    return sum(1 for n in ast.walk(func) if isinstance(n, ast.stmt)) - 1


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}({ast.unparse(node.args)}){ret}"


def extract_functions(source: str, file: str, module: str | None) -> list[FunctionInfo]:
    """Module-level functions and methods of module-level classes (nested functions are part of their parent)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[FunctionInfo] = []

    def add(node: ast.FunctionDef | ast.AsyncFunctionDef, cls: str | None) -> None:
        body0 = node.body[0]
        has_doc = isinstance(body0, ast.Expr) and isinstance(body0.value, ast.Constant) and \
            isinstance(body0.value.value, str)
        body_line = node.body[1].lineno if has_doc and len(node.body) > 1 else body0.lineno
        out.append(FunctionInfo(
            file=file, qualname=f"{cls}.{node.name}" if cls else node.name,
            lineno=min([node.lineno] + [d.lineno for d in node.decorator_list]),
            end_lineno=node.end_lineno or node.lineno, body_lineno=body_line,
            complexity=cyclomatic_complexity(node), statements=_statements(node), class_name=cls,
            is_async=isinstance(node, ast.AsyncFunctionDef), docstring=ast.get_docstring(node) or "",
            signature=_signature(node), module=module,
        ))

    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            add(node, None)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    add(item, node.name)
    return out


def class_outline(source: str, class_name: str) -> str:
    """The class header, its fields/assignments and method signatures: enough for a test writer to build one."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            lines = [f"{''.join('@' + ast.unparse(d) + chr(10) for d in node.decorator_list)}"
                     f"class {node.name}({', '.join(ast.unparse(b) for b in node.bases)}):"]
            doc = ast.get_docstring(node)
            if doc:
                lines.append(f'    """{doc}"""')
            for item in node.body:
                if isinstance(item, ast.AnnAssign | ast.Assign):
                    lines.append("    " + ast.unparse(item))
                elif isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
                    lines.append(f"    {_signature(item)}: ...")
            return "\n".join(lines)
    return ""


def module_header(source: str) -> str:
    """Imports and module-level constants of a source file (context for the test writer)."""
    tree = ast.parse(source)
    keep = [n for n in tree.body if isinstance(n, ast.Import | ast.ImportFrom | ast.Assign | ast.AnnAssign)]
    return "\n".join(ast.unparse(n) for n in keep)


def source_of(source: str, node: ast.AST) -> str:
    """Exact source of a node with decorators, dedented (get_source_segment drops the first line's indent)."""
    lines = source.splitlines()
    start = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])  # type: ignore[attr-defined]
    return textwrap.dedent("\n".join(lines[start - 1:node.end_lineno]))  # type: ignore[attr-defined]


def callers_of(name: str, sources: dict[str, str], limit: int = 3) -> list[str]:
    """Snippets of other functions in the repo that call `name` (shows the writer how it is really used)."""
    found: list[str] = []
    for file, source in sources.items():
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name == name:
                continue
            for call in ast.walk(node):
                if isinstance(call, ast.Call):
                    fn = call.func
                    called = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
                    if called == name:
                        found.append(f"# {file}\n{source_of(source, node)}")
                        break
            if len(found) >= limit:
                return found
    return found
