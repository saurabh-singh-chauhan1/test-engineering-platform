"""Bug history: past fix commits per file, as retrievable chunks.

Bugs cluster: a module that needed fixes before probably has more edge cases. For each commit whose message looks
like a fix (fix, bug, issue #, regression, crash, ...) the diff hunk of every Python file it touched becomes a "bug"
chunk, so the Context Builder can show the writer which edge cases broke before.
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


def bug_chunks(root: Path, *, days: int = 730, max_commits: int = 200, max_chars: int = 1500) -> list[Chunk]:
    if not is_repo(root):
        return []
    prefix = _git(root, "rev-parse", "--show-prefix").strip()
    log = _git(root, "log", f"--since={days} days ago", f"-n{max_commits}", "-i", "-E", f"--grep={FIX}",
               "--format=%x1e%H%x1f%s", "--name-only", "--", ".")
    out: list[Chunk] = []
    for entry in log.split("\x1e"):
        if not entry.strip():
            continue
        head, *files = entry.strip().splitlines()
        sha, _, subject = head.partition("\x1f")
        if not re.search(FIX, subject, re.I):
            continue
        for f in files:
            f = f.strip()
            if not f.endswith(".py") or not f.startswith(prefix):
                continue
            rel = f[len(prefix):]
            diff = _git(root, "show", "--format=", "-U2", sha, "--", rel)
            hunks = "\n".join(ln for ln in diff.splitlines() if not ln.startswith(("diff --git", "index ", "--- ",
                                                                                     "+++ ")))
            if hunks.strip():
                out.append(Chunk("bug", rel, f"{sha[:8]} {subject[:100]}", 0, 0,
                                 f"commit {sha[:8]}: {subject}\n{hunks[:max_chars]}"))
    return out
