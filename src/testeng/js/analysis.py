"""Repo Analyzer for JS/TS: finds the project, its source files and the functions worth testing (tree-sitter).

A function is a candidate when it is a named function declaration, an arrow/function expression bound to a `const`,
or a class method. Its doc comment (the `/** ... */` block right above it) is the spec the tests are checked against.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import tree_sitter as ts

from ..analysis.repo import SKIP_DIRS
from ..domain.models import FunctionInfo

SOURCE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
TEST_MARKERS = (".test.", ".spec.")
TEST_DIRS = {"__tests__", "test", "tests", "spec", "e2e"}
# Branch points for McCabe complexity (tree-sitter node types shared by the JS and TS grammars).
_BRANCHES = {"if_statement", "for_statement", "for_in_statement", "while_statement", "do_statement",
             "switch_case", "catch_clause", "ternary_expression"}
_LOGICAL = {"&&", "||", "??"}
_FUNC_VALUES = {"arrow_function", "function_expression", "function"}


@cache
def _parser(ext: str) -> ts.Parser:
    if ext in (".ts", ".tsx"):
        import tree_sitter_typescript as tst

        lang = tst.language_tsx() if ext == ".tsx" else tst.language_typescript()
    else:
        import tree_sitter_javascript as tsj

        lang = tsj.language()
    return ts.Parser(ts.Language(lang))


def parse(source: str, ext: str) -> ts.Tree:
    return _parser(ext if ext in SOURCE_EXTS else ".js").parse(source.encode("utf-8"))


def text(node: ts.Node, src: bytes) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


@dataclass
class JsProject:
    root: Path
    name: str
    typescript: bool
    source_files: list[str] = field(default_factory=list)   # repo-relative, forward slashes
    test_files: list[str] = field(default_factory=list)
    has_jest: bool = False
    has_stryker: bool = False
    has_node_modules: bool = False

    @property
    def test_ext(self) -> str:
        return ".ts" if self.typescript else ".js"


def is_test_file(rel: str) -> bool:
    parts = rel.split("/")
    return any(m in parts[-1] for m in TEST_MARKERS) or any(p in TEST_DIRS for p in parts[:-1])


def load_project(root: Path) -> JsProject:
    root = root.resolve()
    pkg_path = root / "package.json"
    if not pkg_path.exists():
        raise FileNotFoundError(f"{root} has no package.json: the JS/TS track needs a Node project")
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})}
    proj = JsProject(root=root, name=pkg.get("name") or root.name,
                     typescript="typescript" in deps or (root / "tsconfig.json").exists(),
                     has_jest="jest" in deps, has_stryker="@stryker-mutator/core" in deps,
                     has_node_modules=(root / "node_modules").is_dir())
    for path in sorted(root.rglob("*")):
        rel_parts = path.relative_to(root).parts
        if any(p in SKIP_DIRS or p.startswith(".") for p in rel_parts[:-1]) or not path.is_file():
            continue
        if path.suffix not in SOURCE_EXTS or path.name.endswith(".d.ts") or ".config." in path.name:
            continue
        rel = "/".join(rel_parts)
        (proj.test_files if is_test_file(rel) else proj.source_files).append(rel)
    return proj


def _doc_comment(node: ts.Node, src: bytes) -> str:
    """The /** ... */ block directly above a declaration (above its `export` wrapper if there is one)."""
    anchor = node
    while anchor.parent is not None and anchor.parent.type in ("export_statement", "lexical_declaration",
                                                               "variable_declaration"):
        anchor = anchor.parent
    prev = anchor.prev_named_sibling
    if prev is None or prev.type != "comment" or anchor.start_point[0] - prev.end_point[0] > 1:
        return ""
    raw = text(prev, src)
    if not raw.startswith("/**"):
        return ""
    lines = [ln.strip().removeprefix("*").strip() for ln in raw[3:-2].splitlines()]
    return "\n".join(lines).strip()


def _complexity(body: ts.Node, src: bytes) -> tuple[int, int]:
    """(McCabe complexity, statement count) of a function body, not descending into nested functions."""
    cx, stmts = 1, 0
    stack = list(body.named_children)
    while stack:
        n = stack.pop()
        if n.type in _FUNC_VALUES or n.type in ("function_declaration", "method_definition", "class_declaration"):
            continue
        if n.type in _BRANCHES:
            cx += 1
        elif n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            if op is not None and text(op, src) in _LOGICAL:
                cx += 1
        if n.type.endswith("_statement") or n.type == "lexical_declaration":
            stmts += 1
        stack.extend(n.named_children)
    return cx, max(stmts, 1)


@dataclass(frozen=True)
class JsFunction:
    info: FunctionInfo
    exported: bool      # tests can only import exported functions (or methods of exported classes)

    @property
    def module_path(self) -> str:
        """Source path without extension, e.g. "src/pricing"."""
        return self.info.file.rsplit(".", 1)[0]


def _info(file: str, qualname: str, decl: ts.Node, fn: ts.Node, src: bytes, cls: str | None,
          exported: bool) -> JsFunction:
    body = fn.child_by_field_name("body") or fn
    params = fn.child_by_field_name("parameters") or fn.child_by_field_name("parameter")
    ret = fn.child_by_field_name("return_type")
    cx, stmts = _complexity(body, src)
    sig = (text(params, src) if params is not None else "()") + (text(ret, src) if ret is not None else "")
    return JsFunction(FunctionInfo(
        file=file, qualname=qualname, lineno=decl.start_point[0] + 1, end_lineno=fn.end_point[0] + 1,
        body_lineno=body.start_point[0] + 1, complexity=cx, statements=stmts, class_name=cls,
        is_async=text(fn, src).lstrip().startswith("async"), docstring=_doc_comment(decl, src),
        signature=sig, module=file.rsplit(".", 1)[0]), exported)


def find_functions(file: str, source: str) -> list[JsFunction]:
    ext = "." + file.rsplit(".", 1)[-1]
    src = source.encode("utf-8")
    tree = parse(source, ext)
    out: list[JsFunction] = []

    def visit(node: ts.Node, exported: bool) -> None:
        for child in node.named_children:
            exp = exported or child.type == "export_statement"
            if child.type == "export_statement":
                visit(child, True)
            elif child.type == "function_declaration":
                name = child.child_by_field_name("name")
                if name is not None:
                    out.append(_info(file, text(name, src), child, child, src, None, exp))
            elif child.type in ("lexical_declaration", "variable_declaration"):
                for d in child.named_children:
                    if d.type != "variable_declarator":
                        continue
                    name, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                    if name is not None and value is not None and value.type in _FUNC_VALUES:
                        out.append(_info(file, text(name, src), d, value, src, None, exp))
            elif child.type in ("class_declaration", "abstract_class_declaration"):
                cname = child.child_by_field_name("name")
                body = child.child_by_field_name("body")
                if cname is None or body is None:
                    continue
                for m in body.named_children:
                    if m.type != "method_definition":
                        continue
                    mname = m.child_by_field_name("name")
                    if mname is None or text(mname, src).startswith("#") or text(m, src).startswith("private"):
                        continue
                    out.append(_info(file, f"{text(cname, src)}.{text(mname, src)}", m, m, src,
                                     text(cname, src), exp))

    visit(tree.root_node, False)
    return out
