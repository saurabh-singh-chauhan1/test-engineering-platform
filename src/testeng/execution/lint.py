"""Ruff for generated tests: safe auto-fixes first (unused imports, import order), then blocking checks.

Ruff only parses the code (it never executes it), so it runs on the host, not in the sandbox.
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass

# Rules that reject a test: syntax errors, pyflakes (undefined names, redefined tests...), and the bugbear rules that
# catch tests which check nothing: B015 comparison whose result is unused (a missing `assert`), B017
# `pytest.raises(Exception)`, B018 useless expression.
BLOCKING = "E9,F,B015,B017,B018"
IGNORED = "F841"  # unused local variable: harmless in a test


@dataclass(frozen=True)
class LintIssue:
    line: int
    code: str
    message: str


def _ruff(args: list[str], code: str, filename: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "ruff", *args, "--isolated", "--stdin-filename", filename, "-"],
                          input=code, capture_output=True, text=True, encoding="utf-8", check=False)


def autofix(code: str, filename: str) -> str:
    proc = _ruff(["check", "--fix-only", "--select", "F401,I001,F541", "--exit-zero", "--quiet"], code, filename)
    return proc.stdout if proc.returncode == 0 and proc.stdout.strip() else code


def lint(code: str, filename: str) -> list[LintIssue]:
    proc = _ruff(["check", "--select", BLOCKING, "--ignore", IGNORED, "--output-format", "json", "--exit-zero"],
                 code, filename)
    try:
        items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return []
    return [LintIssue(i["location"]["row"], i.get("code") or "E999", i["message"]) for i in items]
