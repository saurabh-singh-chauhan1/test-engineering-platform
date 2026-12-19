"""Code-aware chunking with tree-sitter, plus a call graph built from the same parse.

Chunks are whole definitions (functions, methods, classes without their method bodies, test functions), Markdown
sections of docs, and bug-fix commits. Splitting on syntax rather than on character counts keeps every chunk a
meaningful unit: a retrieved test is a complete test, a retrieved function is the whole function.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_python as tspython
from tree_sitter import Language, Node, Parser

from ..analysis.repo import is_inside

_PY = Language(tspython.language())


@dataclass(frozen=True)
class Chunk:
    kind: str          # code | test | doc | bug
    file: str
    name: str          # qualname for code/test, heading for doc, subject for bug
    start: int         # 1-based lines (0 for bugs)
    end: int
    text: str

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.file}::{self.name}:{self.start}"

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()[:20]


@dataclass
class CodeGraph:
    """Who calls whom, keyed like FunctionInfo.key ("file::qualname")."""

    calls: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    called_by: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    source: dict[str, Chunk] = field(default_factory=dict)

    def callers(self, key: str, include_tests: bool = False) -> list[Chunk]:
        out = [self.source[k] for k in sorted(self.called_by.get(key, ())) if k in self.source]
        return [c for c in out if include_tests or c.kind != "test"]

    def callees(self, key: str) -> list[Chunk]:
        return [self.source[k] for k in sorted(self.calls.get(key, ())) if k in self.source]

    def tests_calling(self, key: str) -> list[Chunk]:
        return [c for c in self.callers(key, include_tests=True) if c.kind == "test"]


def _parser() -> Parser:
    return Parser(_PY)


def _text(src: bytes, node: Node) -> str:
    return src[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _def_node(node: Node) -> Node:
    return node.child_by_field_name("definition") if node.type == "decorated_definition" else node  # type: ignore[return-value]


def _name(src: bytes, node: Node) -> str:
    n = _def_node(node).child_by_field_name("name")
    return _text(src, n) if n else "?"


def _lines(src: bytes, node: Node) -> str:
    """Full lines of the node (keeps indentation of the first line), dedented."""
    lines = src.decode("utf-8", errors="replace").splitlines()
    block = lines[node.start_point[0]:node.end_point[0] + 1]
    indent = min((len(ln) - len(ln.lstrip()) for ln in block if ln.strip()), default=0)
    return "\n".join(ln[indent:] for ln in block)


def _calls(src: bytes, node: Node) -> set[str]:
    """Names called inside a definition: `f(...)` -> f, `obj.m(...)` / `self.m(...)` -> m."""
    out: set[str] = set()
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type == "call":
            fn = n.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    out.add(_text(src, fn))
                elif fn.type == "attribute":
                    attr = fn.child_by_field_name("attribute")
                    if attr is not None:
                        out.add(_text(src, attr))
        stack.extend(n.children)
    return out


def chunk_python(rel: str, source: str, *, is_test: bool) -> tuple[list[Chunk], dict[str, set[str]]]:
    """Definitions of one file and, for each, the names it calls."""
    src = source.encode("utf-8")
    tree = _parser().parse(src)
    chunks: list[Chunk] = []
    calls: dict[str, set[str]] = {}
    kind = "test" if is_test else "code"

    def add(node: Node, qual: str, k: str) -> None:
        c = Chunk(k, rel, qual, node.start_point[0] + 1, node.end_point[0] + 1, _lines(src, node))
        chunks.append(c)
        calls[qual] = _calls(src, _def_node(node))

    for node in tree.root_node.children:
        d = _def_node(node)
        if d is None:
            continue
        if d.type == "function_definition":
            name = _name(src, node)
            add(node, name, "test" if is_test and name.startswith("test") else kind)
        elif d.type == "class_definition":
            cname = _name(src, node)
            body = d.child_by_field_name("body")
            methods = [m for m in (body.children if body else []) if _def_node(m) is not None
                       and _def_node(m).type == "function_definition"]
            header_end = methods[0].start_point[0] if methods else node.end_point[0] + 1
            header = "\n".join(source.splitlines()[node.start_point[0]:header_end]).rstrip()
            chunks.append(Chunk("code" if not is_test else "test", rel, cname, node.start_point[0] + 1,
                                header_end, header))
            for m in methods:
                mname = _name(src, m)
                add(m, f"{cname}.{mname}", "test" if is_test and mname.startswith("test") else kind)
    return chunks, calls


_HEADING = re.compile(r"^#{1,4} .+$", re.M)


def chunk_markdown(rel: str, text: str, max_chars: int = 1800) -> list[Chunk]:
    out: list[Chunk] = []
    starts = [m.start() for m in _HEADING.finditer(text)] or [0]
    if starts[0] != 0:
        starts.insert(0, 0)
    for i, s in enumerate(starts):
        section = text[s:starts[i + 1] if i + 1 < len(starts) else len(text)].strip()
        if not section:
            continue
        title = section.splitlines()[0].lstrip("# ").strip()[:80]
        line = text[:s].count("\n") + 1
        out.append(Chunk("doc", rel, title, line, line + section.count("\n"), section[:max_chars]))
    return out


def build_graph(code_chunks: list[Chunk], calls: dict[tuple[str, str], set[str]]) -> CodeGraph:
    """Resolve called names to definitions: same class first (self.m), then same file, then anywhere."""
    g = CodeGraph()
    by_name: dict[str, list[Chunk]] = defaultdict(list)
    for c in code_chunks:
        key = f"{c.file}::{c.name}"
        g.source[key] = c
        by_name[c.name.rsplit(".", 1)[-1]].append(c)
    for (file, qual), names in calls.items():
        key = f"{file}::{qual}"
        cls = qual.rsplit(".", 1)[0] if "." in qual else None
        for name in names:
            cands = [c for c in by_name.get(name, []) if c.kind == "code" and f"{c.file}::{c.name}" != key]
            if not cands:
                continue
            same_cls = [c for c in cands if cls and c.file == file and c.name == f"{cls}.{name}"]
            same_file = [c for c in cands if c.file == file]
            chosen = same_cls or same_file or cands
            for c in chosen[:3]:
                g.calls[key].add(f"{c.file}::{c.name}")
                g.called_by[f"{c.file}::{c.name}"].add(key)
    return g


def chunk_repo(root: Path, source_files: list[str], test_files: list[str]) -> tuple[list[Chunk], CodeGraph]:
    chunks: list[Chunk] = []
    calls: dict[tuple[str, str], set[str]] = {}
    for rel, is_test in [(f, False) for f in source_files] + [(f, True) for f in test_files]:
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        cs, cl = chunk_python(rel, text, is_test=is_test)
        chunks += cs
        calls.update({(rel, q): n for q, n in cl.items()})
    for doc in sorted(root.glob("*.md")) + sorted((root / "docs").rglob("*.md") if (root / "docs").is_dir() else []):
        if not is_inside(root, doc):  # a link out of the repo: never read (it would reach the LLM prompt)
            continue
        chunks += chunk_markdown(doc.relative_to(root).as_posix(), doc.read_text(encoding="utf-8", errors="replace"))
    graph = build_graph([c for c in chunks if c.kind in ("code", "test")], calls)
    return chunks, graph
