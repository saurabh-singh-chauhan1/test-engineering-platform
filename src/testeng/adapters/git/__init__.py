"""Git adapter: clone remote repos, measure churn, and find lines changed since a ref (for `--changed`)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=False)
    if check and proc.returncode != 0:
        raise GitError(proc.stderr.strip() or f"git {' '.join(args)} failed")
    return proc.stdout


def is_repo(path: Path) -> bool:
    try:
        return _git(path, "rev-parse", "--is-inside-work-tree", check=True).strip() == "true"
    except (GitError, FileNotFoundError):
        return False


def head_sha(path: Path) -> str:
    return _git(path, "rev-parse", "HEAD", check=False).strip() if is_repo(path) else ""


def clone(url: str, dest: Path, ref: str | None = None) -> Path:
    if not re.match(r"^(https://|git@)[\w.@:/~-]+$", url):
        raise GitError(f"refusing to clone {url!r}: only https:// and git@ URLs are supported")
    dest.parent.mkdir(parents=True, exist_ok=True)
    args = ["git", "clone", "--depth", "200", "--no-tags", url, str(dest)]
    if ref:
        args[2:2] = ["--branch", ref]
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    if proc.returncode != 0:
        raise GitError(proc.stderr.strip())
    return dest


def checkout(path: Path, ref: str) -> None:
    """Fetch `ref` (branch, tag, PR head or sha) and check it out detached."""
    if not re.match(r"^[\w./-]+$", ref) or ref.startswith("-"):  # a leading "-" would be read as an option
        raise GitError(f"invalid ref {ref!r}")
    _git(path, "fetch", "--depth", "200", "origin", ref)
    _git(path, "checkout", "--detach", "FETCH_HEAD")


def churn(path: Path, days: int) -> dict[str, int]:
    """Commits per file (repo-relative path) in the last `days` days. Empty when not a git repo."""
    if not is_repo(path):
        return {}
    prefix = _git(path, "rev-parse", "--show-prefix", check=False).strip()
    out = _git(path, "log", f"--since={days} days ago", "--name-only", "--format=", "--", ".", check=False)
    counts: dict[str, int] = {}
    for line in out.splitlines():
        line = line.strip()
        if line and line.startswith(prefix):
            rel = line[len(prefix):]
            counts[rel] = counts.get(rel, 0) + 1
    return counts


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)


def changed_lines(path: Path, ref: str) -> dict[str, set[int]]:
    """Lines (current numbering) added or modified since `ref`, per file, including uncommitted changes."""
    if not is_repo(path):
        raise GitError(f"{path} is not a git repository, so --changed cannot be used")
    prefix = _git(path, "rev-parse", "--show-prefix", check=False).strip()
    diff = _git(path, "diff", "-U0", "--no-color", ref, "--", ".")
    out: dict[str, set[int]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[4:].strip()
            current = name[2:][len(prefix):] if name.startswith("b/") else None
        elif current and line.startswith("@@"):
            m = _HUNK.match(line)
            if m:
                start, count = int(m.group(1)), int(m.group(2) or 1)
                out.setdefault(current, set()).update(range(start, start + max(count, 1)))
    return out
