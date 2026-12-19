"""Runs pytest (optionally under coverage) inside the sandbox and reads back structured results."""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ..analysis.coverage_data import CoverageReport, load_coverage
from ..analysis.repo import RepoProfile
from ..domain.models import TestCaseResult
from ..observability import SANDBOX_SECONDS, span, timed
from ..ports import ExecResult, Sandbox
from .workspace import META, Workspace


def unit_of(nodeid: str) -> str:
    """'tests/x.py::test_a[1-2]' -> 'test_a'; 'tests/x.py::TestC::test_b' -> 'TestC::test_b'."""
    tail = nodeid.split("::", 1)[1] if "::" in nodeid else nodeid
    return tail.split("[", 1)[0]


@dataclass
class PytestRun:
    exec: ExecResult
    results: list[TestCaseResult] = field(default_factory=list)
    coverage: CoverageReport | None = None
    exitstatus: int | None = None

    @property
    def by_unit(self) -> dict[str, str]:
        """Worst outcome per test function (a parametrised test fails if any case fails)."""
        rank = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
        out: dict[str, str] = {}
        for r in self.results:
            if rank.get(r.outcome, 0) >= rank.get(out.get(r.unit, "passed"), 0):
                out[r.unit] = r.outcome
        return out

    @property
    def failed(self) -> list[TestCaseResult]:
        return [r for r in self.results if r.outcome in ("failed", "error")]

    @property
    def crashed(self) -> bool:
        """pytest itself did not finish normally (timeout, internal error, nothing written)."""
        return self.exec.timed_out or self.exitstatus is None or self.exitstatus >= 3

    def summary(self) -> str:
        if self.exec.timed_out:
            return f"timed out after {self.exec.duration:.0f}s"
        counts: dict[str, int] = {}
        for r in self.results:
            counts[r.outcome] = counts.get(r.outcome, 0) + 1
        text = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "no tests ran"
        if self.exitstatus is None:
            tail = (self.exec.stderr or self.exec.stdout).strip().splitlines()[-3:]
            text += " (pytest did not finish: " + " | ".join(tail) + ")"
        return text


def relativize(text: str, root: Path) -> str:
    """Strip the workspace's absolute path from tool output (Hypothesis's explanations print absolute paths).

    Every run works in a different folder, so leaving the path in would make prompts differ between runs, defeating
    the LLM cache on resume and breaking replayed evals."""
    if not text:
        return text
    variants = {str(root), str(root).replace("\\", "/"), root.as_posix(), "/work"}
    for v in sorted(variants, key=len, reverse=True):
        text = re.sub(re.escape(v) + r"[\\/]", "", text, flags=re.I if os.name == "nt" else 0)
    if os.name == "nt":  # tests\test_a.py:21 -> tests/test_a.py:21, so Windows and Linux prompts are the same
        text = _WIN_PATH.sub(lambda m: m.group(1).replace("\\", "/"), text)
    return text


_WIN_PATH = re.compile(r"(?<![\w\\:])((?:[\w.-]+\\)+[\w.-]+\.py)\b")  # a repo-relative path with backslashes


class PytestRunner:
    def __init__(self, sandbox: Sandbox, workspace: Workspace, profile: RepoProfile, *, omit: list[str] | None = None,
                 timeout: float = 600):
        self.sandbox = sandbox
        self.ws = workspace
        self.profile = profile
        self.timeout = timeout
        # Set while services run (integration tests): e.g. TESTENG_POSTGRES_DSN and TESTENG_ALLOW_CONNECT.
        self.service_env: dict[str, str] = {}
        self._write_rcfile(omit or [])

    def _write_rcfile(self, omit: list[str]) -> None:
        sources = ", ".join(self.profile.source_roots)
        omit_all = ["*/tests/*", "tests/*", "*/test_*.py", "*conftest.py", "setup.py", f"{META}/*", *omit]
        self.ws.write(f"{META}/coveragerc", "[run]\nbranch = True\nrelative_files = True\n"
                      f"source = {sources}\nomit =\n" + "".join(f"    {o}\n" for o in omit_all))

    def _env(self, extra: dict[str, str]) -> dict[str, str]:
        paths = [f"{META}/plugin", *self.profile.pythonpath]
        return {**getattr(self.sandbox, "base_env", {}), "PYTHONPATH": self.sandbox.pathsep.join(paths),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", **self.service_env,
                **extra}

    def run(self, selection: list[str], *, coverage: bool = False, guard: bool = False, seed: int | None = None,
            stop_first: bool = False, timeout: float | None = None, label: str = "run",
            hash_seed: int | None = None) -> PytestRun:
        """`seed` shuffles the test order (and sets the hash seed); `hash_seed` alone keeps the given order."""
        tag = f"{label}-{uuid.uuid4().hex[:8]}"
        results_rel = f"{META}/results/{tag}.json"
        env = {"TESTENG_RESULTS": results_rel}
        if guard:
            env["TESTENG_GUARD"] = "1"
        if seed is not None:
            env["TESTENG_SHUFFLE_SEED"] = str(seed)
            env["PYTHONHASHSEED"] = str(seed)
        else:
            env["PYTHONHASHSEED"] = str(hash_seed or 0)
        pytest_args = ["-p", "_testeng_plugin", *getattr(self.sandbox, "plugin_args", []), "-p", "no:cacheprovider", "-p", "no:randomly", "-q", "--tb=short",
                       "-o", "addopts=", "--rootdir=.", "--color=no", *(["-x"] if stop_first else []), *selection]
        py = self.sandbox.python
        if coverage:
            env["TESTENG_CONTEXTS"] = "1"
            data_rel = f"{META}/cov/{tag}.coverage"
            json_rel = f"{META}/cov/{tag}.json"
            self.ws.path(data_rel).parent.mkdir(parents=True, exist_ok=True)
            args = [py, "-m", "coverage", "run", f"--rcfile={META}/coveragerc", f"--data-file={data_rel}",
                    "-m", "pytest", *pytest_args]
        else:
            args = [py, "-m", "pytest", *pytest_args]
        kind = "coverage" if coverage else label
        with span("sandbox.pytest", **{"testeng.sandbox": self.sandbox.name, "testeng.kind": kind,
                                       "testeng.selection": len(selection)}) as sp, \
                timed(SANDBOX_SECONDS, sandbox=self.sandbox.name, kind=kind):
            ex = self.sandbox.run(self.ws.root, args, env=self._env(env), timeout=timeout or self.timeout)
            sp.set_attribute("testeng.timed_out", ex.timed_out)
        run = PytestRun(exec=ex)
        results_path = self.ws.path(results_rel)
        if results_path.exists():
            data = json.loads(results_path.read_text(encoding="utf-8"))
            run.exitstatus = data.get("exitstatus")
            root = self.ws.root.resolve()
            run.results = [TestCaseResult(nodeid=r["nodeid"], unit=unit_of(r["nodeid"]), outcome=r["outcome"],
                                          duration=float(r.get("duration", 0.0)),
                                          message=relativize(r.get("message", ""), root),
                                          details=relativize(r.get("details", ""), root))
                           for r in data.get("results", [])]
            results_path.unlink()
        if coverage and not ex.timed_out:
            rep = self.sandbox.run(self.ws.root, [py, "-m", "coverage", "json", f"--rcfile={META}/coveragerc",
                                                  f"--data-file={data_rel}", "-o", json_rel, "-q",
                                                  "--ignore-errors"],
                                   env=self._env({}), timeout=120)
            if rep.returncode == 0 and self.ws.path(json_rel).exists():
                run.coverage = load_coverage(self.ws.path(json_rel), self.ws.path(data_rel), self.ws.root)
        return run
