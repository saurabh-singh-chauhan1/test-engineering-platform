"""Runs Playwright tests (pytest-playwright) against a live app and reads back results, routes and failure pages.

E2E tests must reach the app over the network, so they run as a local subprocess (not in the network-less unit
sandbox), with secrets stripped from the environment. Point them at a staging or local instance, never production.
"""

from __future__ import annotations

import json
import shutil
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from ..adapters.sandbox.local import LocalSandbox
from ..domain.models import TestCaseResult
from ..execution.pytest_runner import PytestRun, unit_of

RECORDER = Path(__file__).with_name("_record.py")
PLUGIN = Path(__file__).resolve().parents[1] / "execution" / "_testeng_plugin.py"


@dataclass
class E2ERun(PytestRun):
    routes: dict[str, list[str]] = field(default_factory=dict)
    failures: dict[str, dict] = field(default_factory=dict)

    def routes_by_unit(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for nodeid, routes in self.routes.items():
            out.setdefault(unit_of(nodeid), set()).update(routes)
        return out


class E2ERunner:
    def __init__(self, test_dir: Path, base_url: str, *, reset_url: str | None = None, timeout: float = 300):
        self.dir = test_dir
        self.base_url = base_url
        self.reset_url = reset_url
        self.timeout = timeout
        self.sandbox = LocalSandbox()
        self.dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(RECORDER, self.dir / "conftest.py")
        (self.dir / ".testeng").mkdir(exist_ok=True)
        shutil.copyfile(PLUGIN, self.dir / ".testeng" / "_testeng_plugin.py")

    def run(self, selection: list[str] | None = None, *, seed: int | None = None) -> E2ERun:
        tag = uuid.uuid4().hex[:8]
        results = self.dir / ".testeng" / f"results-{tag}.json"
        record = self.dir / ".testeng" / f"record-{tag}.json"
        env = {"PYTHONPATH": ".testeng", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONDONTWRITEBYTECODE": "1",
               "TESTENG_RESULTS": str(results), "TESTENG_E2E_RECORD": str(record), "PYTHONIOENCODING": "utf-8"}
        if self.reset_url:
            env["TESTENG_E2E_RESET_URL"] = self.reset_url
        if seed is not None:
            env["TESTENG_SHUFFLE_SEED"] = str(seed)
        args = [sys.executable, "-m", "pytest", "-p", "_testeng_plugin", "-p", "pytest_playwright.pytest_playwright",
                "-p", "no:cacheprovider", "-q", "--tb=short", "-o", "addopts=", "--rootdir=.",
                "--base-url", self.base_url, *(selection or ["."])]
        ex = self.sandbox.run(self.dir, args, env=env, timeout=self.timeout)
        run = E2ERun(exec=ex)
        if results.exists():
            data = json.loads(results.read_text(encoding="utf-8"))
            run.exitstatus = data.get("exitstatus")
            run.results = [TestCaseResult(r["nodeid"], unit_of(r["nodeid"]), r["outcome"], r.get("duration", 0.0),
                                          r.get("message", ""), r.get("details", "")) for r in data["results"]]
            results.unlink()
        if record.exists():
            data = json.loads(record.read_text(encoding="utf-8"))
            run.routes, run.failures = data.get("routes", {}), data.get("failures", {})
            record.unlink()
        return run
