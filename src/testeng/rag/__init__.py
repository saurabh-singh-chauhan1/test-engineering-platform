"""Code index (Phase 3): tree-sitter chunks, a call graph, bug history and hybrid retrieval.

`CodeIndex.context_for(function)` answers what the test writer needs beyond the function itself:
- graph retrieval: its real callers and the functions it calls (any module), from the call graph;
- style matching: existing tests that call it, or that are most similar to it, so new tests follow the repo's
  fixtures, naming and assertion style;
- bug history: past fix commits that touched its file (edge cases that broke before);
- docs: README/docs sections that mention it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..domain.models import FunctionInfo
from .bugs import bug_chunks
from .chunks import Chunk, chunk_repo
from .index import HybridIndex

__all__ = ["Chunk", "CodeIndex", "Retrieved"]


@dataclass
class Retrieved:
    callers: list[Chunk] = field(default_factory=list)
    callees: list[Chunk] = field(default_factory=list)
    tests: list[Chunk] = field(default_factory=list)
    bugs: list[Chunk] = field(default_factory=list)
    docs: list[Chunk] = field(default_factory=list)


class CodeIndex:
    def __init__(self, root: Path, source_files: list[str], test_files: list[str], *, mode: str = "hybrid",
                 cache_path: Path | None = None, bug_days: int = 730):
        self.root = root
        chunks, self.graph = chunk_repo(root, source_files, test_files)
        chunks += bug_chunks(root, days=bug_days)
        self.chunks = chunks
        self.index = HybridIndex(chunks, mode=mode if mode != "off" else "bm25", cache_path=cache_path)

    def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for c in self.chunks:
            out[c.kind] = out.get(c.kind, 0) + 1
        out["call_edges"] = sum(len(v) for v in self.graph.calls.values())
        return out

    def context_for(self, fn: FunctionInfo, *, known_tests: list[str] = (), k_tests: int = 3) -> Retrieved:
        key = fn.key
        query = f"{fn.qualname} {fn.name} {fn.signature} {fn.docstring}"
        r = Retrieved(callers=self.graph.callers(key)[:3], callees=self.graph.callees(key)[:4])
        known = {t.split("::")[-1].split("[")[0] for t in known_tests}
        direct = [c for c in self.graph.tests_calling(key) if c.name.rsplit(".", 1)[-1] not in known]
        similar = self.index.search(query, k=k_tests + len(direct), kinds={"test"},
                                    exclude={c.id for c in direct})
        stem = fn.file.rsplit("/", 1)[-1].removesuffix(".py")
        same_module = {f"test_{stem}.py", f"{stem}_test.py"}
        # stable sort: tests from the matching test module first, retrieval order otherwise
        similar.sort(key=lambda c: c.file.rsplit("/", 1)[-1] not in same_module)
        r.tests = (direct + [c for c in similar if c.name.rsplit(".", 1)[-1] not in known])[:k_tests]
        r.bugs = self.index.search(query, k=3, kinds={"bug"}, files={fn.file})
        r.docs = [c for c in self.index.search(query, k=4, kinds={"doc"}) if fn.name in c.text][:2]
        return r
