"""Bug history: past fix commits per file, as retrievable chunks.

Bugs cluster: a module that needed fixes before probably has more edge cases. For each commit whose message looks
like a fix (fix, bug, issue #, regression, crash, ...) the diff hunk of every Python file it touched becomes a "bug"
chunk, so the Context Builder can show the writer which edge cases broke before.

A commit that creates a file fixed nothing in it, and the boundary commit of a shallow clone (CI checkouts fetch one
commit) shows every file as created, whatever its message says: neither counts.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from ..adapters.git import is_repo
from .chunks import Chunk

FIX = r"\b(fix(es|ed)?|bug|issue|regression|crash|error|broken|wrong|hotfix|patch)\b|#\d+"


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False)
    return proc.stdout if proc.returncode == 0 else ""


def _shallow_boundary(root: Path) -> set[str]:
    """Commits whose parents were not fetched (empty unless the clone is shallow)."""
    rel = _git(root, "rev-parse", "--git-path", "shallow").strip()
    path = Path(rel) if Path(rel).is_absolute() else root / rel
    return set(path.read_text(encoding="utf-8").split()) if rel and path.is_file() else set()


def bug_chunks(root: Path, *, days: int = 730, max_commits: int = 200, max_chars: int = 1500) -> list[Chunk]:
    if not is_repo(root):
        return []
    prefix = _git(root, "rev-parse", "--show-prefix").strip()
    shallow = _shallow_boundary(root)
    log = _git(root, "log", f"--since={days} days ago", f"-n{max_commits}", "-i", "-E", f"--grep={FIX}",
               "--format=%x1e%H%x1f%s", "--name-only", "--", ".")
    out: list[Chunk] = []
    for entry in log.split("\x1e"):
        if not entry.strip():
            continue
        head, *files = entry.strip().splitlines()
        sha, _, subject = head.partition("\x1f")
        if not re.search(FIX, subject, re.I) or sha in shallow:
            continue
        for f in files:
            f = f.strip()
            if not f.endswith(".py") or not f.startswith(prefix):
                continue
            rel = f[len(prefix):]
            diff = _git(root, "show", "--format=", "-U2", sha, "--", rel)
            if re.search(r"^new file mode", diff, re.M):
                continue
            hunks = "\n".join(ln for ln in diff.splitlines() if not ln.startswith(("diff --git", "index ", "--- ",
                                                                                     "+++ ")))
            if hunks.strip():
                out.append(Chunk("bug", rel, f"{sha[:8]} {subject[:100]}", 0, 0,
                                 f"commit {sha[:8]}: {subject}\n{hunks[:max_chars]}"))
    return out
