"""Read coverage results: totals from coverage's JSON report, per-test items from its SQLite data file.

Per-test coverage comes from dynamic contexts (our pytest plugin labels each test's coverage with its node id).
With branch coverage on, coverage.py stores *arcs* per context; lines are the arcs' endpoints. Arcs are read straight
from the data file with one SQL query instead of one API call per test, which matters for large suites.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from ..domain.gates import branch_item, line_item


@dataclass
class FileCoverage:
    statements: set[int] = field(default_factory=set)
    executed: set[int] = field(default_factory=set)
    branches: set[tuple[int, int]] = field(default_factory=set)         # all possible branch arcs
    executed_branches: set[tuple[int, int]] = field(default_factory=set)


@dataclass
class CoverageReport:
    percent: float
    files: dict[str, FileCoverage]
    per_context: dict[str, set[str]]   # test node id -> line/branch items it executed
    all_items: set[str]

    def to_json(self) -> dict:
        return {
            "percent": self.percent,
            "files": {f: {"statements": sorted(c.statements), "executed": sorted(c.executed),
                          "branches": sorted(c.branches), "executed_branches": sorted(c.executed_branches)}
                      for f, c in self.files.items()},
            "per_context": {k: sorted(v) for k, v in self.per_context.items()},
            "all_items": sorted(self.all_items),
        }

    @classmethod
    def from_json(cls, d: dict) -> CoverageReport:
        files = {f: FileCoverage(set(c["statements"]), set(c["executed"]), {tuple(b) for b in c["branches"]},
                                 {tuple(b) for b in c["executed_branches"]}) for f, c in d["files"].items()}
        return cls(d["percent"], files, {k: set(v) for k, v in d["per_context"].items()}, set(d["all_items"]))

    def function_stats(self, file: str, start: int, end: int) -> tuple[int, int, int, int]:
        """(lines total, lines covered, branches total, branches covered) inside a line range."""
        fc = self.files.get(file)
        if fc is None:
            return 0, 0, 0, 0
        stmts = {ln for ln in fc.statements if start <= ln <= end}
        br = {b for b in fc.branches if start <= b[0] <= end}
        return (len(stmts), len(stmts & fc.executed), len(br), len(br & fc.executed_branches))

    def tests_covering(self, file: str, start: int, end: int) -> list[str]:
        prefix = f"L|{file}|"
        out = []
        for ctx, items in self.per_context.items():
            if any(i.startswith(prefix) and start <= int(i.rsplit("|", 1)[1]) <= end for i in items):
                out.append(ctx)
        return sorted(out)

    def items_in(self, file: str, start: int, end: int) -> set[str]:
        """All coverable items (statements and branch arcs) of a line range: the 'universe' for a target."""
        fc = self.files.get(file)
        if fc is None:
            return set()
        lines = {line_item(file, ln) for ln in fc.statements if start <= ln <= end}
        arcs = {branch_item(file, a, b) for a, b in fc.branches if start <= a <= end}
        return lines | arcs


def _norm(path: str, root: Path | None) -> str:
    p = path.replace("\\", "/")
    if root is not None and Path(p).is_absolute():
        try:
            p = Path(p).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    return p.removeprefix("./")


def load_coverage(json_path: Path, data_path: Path, root: Path | None = None) -> CoverageReport:
    report = json.loads(json_path.read_text(encoding="utf-8"))
    files: dict[str, FileCoverage] = {}
    for path, info in report.get("files", {}).items():
        fc = FileCoverage(
            statements=set(info.get("executed_lines", [])) | set(info.get("missing_lines", [])),
            executed=set(info.get("executed_lines", [])),
            executed_branches={tuple(b) for b in info.get("executed_branches", [])},
        )
        fc.branches = fc.executed_branches | {tuple(b) for b in info.get("missing_branches", [])}
        files[_norm(path, root)] = fc
    percent = float(report.get("totals", {}).get("percent_covered", 0.0))

    per_context: dict[str, set[str]] = {}
    all_items: set[str] = set()
    for fname, fc in files.items():
        all_items |= {line_item(fname, ln) for ln in fc.executed}
        all_items |= {branch_item(fname, a, b) for a, b in fc.executed_branches}
    if data_path.exists():
        con = sqlite3.connect(f"file:{data_path.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT f.path, c.context, a.fromno, a.tono FROM arc a "
                               "JOIN file f ON f.id = a.file_id JOIN context c ON c.id = a.context_id").fetchall()
        except sqlite3.DatabaseError:
            rows = []
        finally:
            con.close()
        for path, ctx, a, b in rows:
            if not ctx:
                continue
            fname = _norm(path, root)
            fc = files.get(fname)
            if fc is None:
                continue
            items = per_context.setdefault(ctx, set())
            for ln in (a, b):
                if ln > 0 and ln in fc.statements:
                    items.add(line_item(fname, ln))
            if (a, b) in fc.branches:
                items.add(branch_item(fname, a, b))
    return CoverageReport(percent=percent, files=files, per_context=per_context, all_items=all_items)
